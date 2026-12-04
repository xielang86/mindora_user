"""analysis_content.py — LLM 分析内容的生成与检索。

从 user_server.py 拆出（原 UserProfileServ 的职责C）：
  - calc_sleep_insight / calc_analysis_reports：update_profile 后台任务中生成，
    按新鲜期/周期复用，结果写入画像（sleep_insight / analysis_reports）
  - _find_analysis_report / _visible_insight_dict：请求时从画像检索已生成内容

通过 get_llm 回调取 LLM 实例（而不是构造时固化），兼容测试在构造后替换 llm 的用法。
"""
import datetime
import hashlib
import json
import logging
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from analysis_fallback import (
  _canonical_lang as _fallback_lang,
  build_fallback_insight,
  build_fallback_report,
)
from common.languages import account_language as _profile_language, normalize_language
from common.sleep_copy import WEEK_SECONDS, recent_copy, variants
from llm import extract_sleep_context
from llm.analysis import polish_output_ok as _polish_output_ok
from insight_rules_config import get_insight_rules
from user_profile import (
  UserProfile, SleepInsightReport, AnalysisTextReport, BedtimeAdvice, WeeklySleepCopy, bedtime_advice_due,
  ANALYSIS_REPORT_KEYS, ANALYSIS_REPORT_RETENTION,
  compute_recent_sleep_stats, active_sleep_plan,
)


def _resolve_tz(tz_name: Optional[str]) -> datetime.tzinfo:
  """画像上记录的最近请求时区 → tzinfo；缺失/非法回退 UTC（不告警，读路径太吵）。"""
  if tz_name:
    try:
      return ZoneInfo(tz_name)
    except Exception:
      pass
  return datetime.timezone.utc


def _today_in_tz(tz_name: Optional[str]) -> datetime.date:
  return datetime.datetime.now(_resolve_tz(tz_name)).date()


def _last_attempt(reports, language: str) -> int:
  return max((r.llm_attempted_at or (r.generated_at if r.llm_used else 0) or 0
              for r in reports if r and r.language == language), default=0)


def recent_sleep_night(profile: UserProfile, now: int) -> int:
  from insight_rules import is_valid_night
  return max((row.timestamp for row in profile.sleep_data
              if now - WEEK_SECONDS < row.timestamp <= now and is_valid_night(row)), default=0)


def bedtime_advice_data_stale(profile: UserProfile, now: int) -> bool:
  advice = profile.bedtime_advice
  return bool(advice and advice.llm_used is not False and not recent_sleep_night(profile, now))


def decide_weekly_sleep_copy(profile: Optional[UserProfile], now: int) -> Optional[WeeklySleepCopy]:
  """Weekly decision point. Add profile and trend eligibility rules here."""
  if profile is None or not (latest_night := recent_sleep_night(profile, now)):
    return None
  if profile.weekly_sleep_copy:
    last = max(item.attempted_at for item in profile.weekly_sleep_copy)
  else:
    legacy = [profile.sleep_insight, *(r for rows in profile.analysis_reports.values() for r in rows)]
    last = max((_last_attempt([r], r.language) for r in legacy if r), default=0)
    if profile.bedtime_advice and profile.bedtime_advice.llm_used is not False:
      last = max(last, profile.bedtime_advice.generated_at)
  if now - last < WEEK_SECONDS:
    return None
  return WeeklySleepCopy(attempted_at=now, language=_profile_language(profile), latest_night=latest_night)


def _llm_copy_current(profile: UserProfile, report) -> bool:
  if not report.llm_used:
    return True
  now = int(time.time())
  return now - WEEK_SECONDS < (report.generated_at or 0) <= now and bool(recent_sleep_night(profile, now))


def _copy_context(uid, profile, conclusions, language, now) -> dict:
  return {
    "recent_copy": recent_copy(profile, language, now),
    "approved_text_variants": {c.key: variants(uid, profile, c.key, language, c.text, now, limit=3)
                               for c in conclusions if c.visible and c.text},
  }


def _active_plan_digest(profile: UserProfile) -> Optional[dict]:
  """进指纹/进 prompt 的计划摘要：只取影响分析结果的字段。"""
  plan = active_sleep_plan(profile)
  if plan is None:
    legacy = profile.sleep_plan
    return legacy.model_dump(mode="json") if legacy else None
  return {
    "plan_id": plan.plan_id, "kind": plan.kind,
    "target_minutes": plan.target_minutes,
    "sleep_time": plan.sleep_time, "wake_time": plan.wake_time,
    "activated_at": plan.activated_at,
  }


def explore_input_fingerprint(profile: UserProfile, language: str) -> str:
  """Invalidate same-day cached prose when source data or scoring rules change."""
  from analysis_score import SCORE_VERSION, INDEX_VERSION
  payload = {
    "version": ["analysis-v3-score-and-provenance-v2", SCORE_VERSION, INDEX_VERSION],
    "language": language,
    "timezone": str(_resolve_tz(profile.last_request_timezone)),
    "sleep_data": [r.model_dump(mode="json") for r in profile.sleep_data],
    "behaviors": profile.behaviors,
    "mindora_record": profile.mindora_record,
    # 账号级计划（active 那条）：目标时长变了，goal_achieved 与时长分都会变，
    # 必须进指纹，否则改目标当天的缓存文案不会刷新
    "sleep_plan": _active_plan_digest(profile),
  }
  return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class AnalysisContentService:
  def __init__(self, get_llm):
    """get_llm: 无参回调，返回 SleepAnalysisLLM 实例（可为 None）。"""
    self._get_llm = get_llm

  @property
  def llm(self):
    return self._get_llm()

  def calc_bedtime_advice(self, uid: str, profile: UserProfile, force: bool = False, *,
                           allow_online: bool = True, weekly: Optional[WeeklySleepCopy] = None) -> Optional[BedtimeAdvice]:
    """Generate one advice item when absent or at least seven days old."""
    language = _profile_language(profile)
    now = int(time.time())
    if (weekly is None and not force and not bedtime_advice_due(profile, now=now, language=language)
        and (allow_online or not bedtime_advice_data_stale(profile, now))):
      return None

    class _AdviceData:
      date = ""
      start_date = ""
      end_date = ""

    data = _AdviceData()
    data.language = language
    ctx = extract_sleep_context(profile, data)
    if profile.sleep_health and profile.sleep_health.improvement_goal:
      ctx["improvement_goal"] = profile.sleep_health.improvement_goal
    if profile.sleep_mode and profile.sleep_mode.start_time:
      ctx["sleep_mode_start_time"] = profile.sleep_mode.start_time
    ctx["recent_copy"] = recent_copy(profile, language, now)
    previous = profile.bedtime_advice
    previous_text = (previous.content if previous and previous.language == language
                     and 0 <= now - previous.generated_at <= 2 * WEEK_SECONDS else None)
    ctx["previous_bedtime_advice"] = previous_text[:220] if previous_text else None
    result = None
    if weekly is not None:
      import insight_rules as ir
      base = ir.compute_baselines(profile, _resolve_tz(profile.last_request_timezone))
      weekly.summary_facts = ir.rule_trend(profile, base, language, 7).text
      ctx["weekly_summary_choices"] = variants(
        uid, profile, "trend7", language, weekly.summary_facts, now, limit=3,
      )
      if weekly.summary_facts:
        ctx["weekly_summary_choices"].append(weekly.summary_facts)
      ctx["weekly_review"] = True
      prior_weeks = [item for item in profile.weekly_sleep_copy if item.language == language and (item.summary or item.advice)]
      ctx["previous_weekly_copy"] = [
        {"summary": item.summary[:300], "advice": item.advice[:220]}
        for item in prior_weeks[-2:]
      ]
      seen = {item.summary for item in prior_weeks}
      unused = [text for text in ctx["weekly_summary_choices"] if text not in seen]
      if unused:
        ctx["weekly_summary_choices"] = unused
    if allow_online and self.llm and self.llm.enabled:
      try:
        result = self.llm.generate_sync("bedtime_advice", ctx, language, [])
      except Exception as e:
        logging.warning("bedtime advice generation failed for uid=%s: %s", uid, e)
    if weekly is not None:
      choices = ctx["weekly_summary_choices"]
      summary = result.get("summary") if isinstance(result, dict) else None
      weekly.summary = summary if summary in choices else next(iter(choices), "")
    content = result.get("content") if isinstance(result, dict) else None
    previous_advice = {previous_text}
    if weekly is not None:
      previous_advice.update(item.advice for item in prior_weeks[-2:])
    llm_used = not (
        not isinstance(content, str) or not content.strip() or len(content) > 500
        or content.strip() in previous_advice
        or any(term.casefold() in content.casefold() for term in get_insight_rules()["forbidden_terms"])
    )
    if not llm_used:
      import insight_rules as ir
      state, base, conclusions = ir.build_night_conclusions(profile, language)
      facts = (ir.rule_advice(profile, base, state, conclusions, language).text
               if state not in {"empty", "single_night"} else "")
      if not facts:
        facts = ("今晚可以记下上床和起床时间，方便回顾这一周的作息。"
                 if language == "zh-Hans" else "Try noting your bedtime and wake time to review your routine this week.")
      choices = variants(uid, profile, "bedtime_advice", language, facts, now, limit=3)
      content = next((text for text in choices if text not in previous_advice and len(text) <= 500), facts)
    if weekly is not None:
      weekly.advice = content.strip()
    return BedtimeAdvice(content=content.strip(), language=language, generated_at=now, llm_used=llm_used)

  _INSIGHT_MODULE_KEYS = [
    ("greeting", 0),
    ("onset", 1),
    ("architecture", 2),
    ("intervention", 3),
    ("scene_preference", 4),
    ("micro_education", 5),
  ]

  def calc_sleep_insight(self, uid: str, profile: UserProfile, force: bool = False, *,
                         allow_online: bool = True) -> Optional[SleepInsightReport]:
    """Generate the 6-module insight report (mindora_advice.md 模块0-5).

    生成方式（对照规范 v3 §4）：规则引擎先算结构化结论并填模板（llm_used=False，
    立即可用、LLM 挂了也不影响输出）；LLM 启用时仅在既定事实上润色 title/content
    （evidence/action 保留规则值），校验失败保留模板文案。

    复用策略（醒后每日更新机制）：报告日期与最新有效夜不符，或有比 generated_at 更新的夜晚就重算；
    没有新夜晚时 7 天内复用（慢速刷新兜底），超过 7 天也重算。
    """
    import insight_rules as ir  # 延迟 import 避免顶层循环依赖

    existing = profile.sleep_insight
    now = int(time.time())
    lang = _profile_language(profile)
    last_attempt = _last_attempt([existing], lang)
    today_str = ir.anchor_date(profile, _resolve_tz(profile.last_request_timezone)).isoformat()
    if not profile.sleep_data:
      # 零睡眠记录：模板兜底（通用建议 + Mindora 引导，不烧 LLM）。
      # 没有数据时，用目标语言的模板替换其他语言的旧文案。
      if existing is not None and existing.language == _fallback_lang(lang):
        return existing
      return build_fallback_insight(
        profile, lang,
        _today_in_tz(profile.last_request_timezone).isoformat(), now,
      )
    if not force and existing and existing.generated_at and existing.llm_used \
        and existing.language == lang and existing.date == today_str \
        and existing.input_fingerprint == explore_input_fingerprint(profile, lang):
      newest_sleep_ts = max(
        (int(r.timestamp or 0) for r in (profile.sleep_data or [])), default=0,
      )
      has_new_night = newest_sleep_ts > existing.generated_at
      if not has_new_night and now - existing.generated_at < 7 * 86400:
        logging.info(f"sleep_insight still fresh for uid={uid}, skipping regeneration")
        return existing
    # existing 是兜底（llm_used=False）或语言已漂移 → 有真实夜晚了，重新生成替换之

    report_tz = profile.last_request_timezone
    # 报告日期锚定最近有效夜（停戴用户展示最后一夜），generated_at 仍是真实生成时刻
    today_str = ir.anchor_date(profile, _resolve_tz(report_tz)).isoformat()

    # ── 规则引擎：结构化结论 + 模板渲染（兜底文案，LLM 不可用也能输出）──
    _, _, night_conclusions = ir.build_night_conclusions(profile, lang)
    edu = ir.micro_education(profile, lang)
    by_key = {c.key: c for c in night_conclusions}
    by_key[edu.key] = edu

    report_data: dict[str, Any] = {
      "input_fingerprint": explore_input_fingerprint(profile, lang),
      "date": today_str, "language": lang, "generated_at": now, "llm_used": False,
      "llm_attempted_at": last_attempt or None,
    }
    for key, module_id in self._INSIGHT_MODULE_KEYS:
      c = by_key.get(key)
      if c is None:
        report_data[key] = {"module_id": module_id}
        continue
      report_data[key] = {
        "module_id": module_id,
        "title": c.title,
        "content": c.text,
        "evidence": c.evidence or [],
        "action": c.action or "",
        "visible": c.visible,
      }
    try:
      report = SleepInsightReport(**report_data)
    except ValidationError as e:
      logging.error(f"invalid rule-built insight report for uid={uid}: {e}")
      return existing

    # ── LLM 润色（可选）：只重写 title/content，校验失败保留模板 ──
    if allow_online and self.llm and self.llm.enabled and (force or now - last_attempt >= WEEK_SECONDS):
      class _FakeData:
        date = today_str
        start_date = None
        end_date = None
        language = lang
      ctx = extract_sleep_context(profile, _FakeData())
      ctx["conclusions"] = [c.to_llm_dict() for c in night_conclusions]
      ctx.update(_copy_context(uid, profile, night_conclusions, lang, now))
      report.llm_attempted_at = now
      try:
        llm_result = self.llm.generate_sync("sleep_insight_polish", ctx, lang, [])
      except Exception as e:
        logging.warning("sleep insight polish failed for uid=%s: %s", uid, e)
        llm_result = None
      if llm_result and _polish_output_ok(llm_result, night_conclusions, lang, ctx["approved_text_variants"]):
        for key, _mid in self._INSIGHT_MODULE_KEYS:
          m = llm_result.get(key) or {}
          module = getattr(report, key, None)
          if module is None:
            continue
          if m.get("title"):
            module.title = m["title"]
          if m.get("text"):
            module.content = m["text"]
        report.llm_used = True
      elif llm_result:
        logging.info(f"sleep_insight polish rejected by validator for uid={uid}, keeping rule text")

    # 模块3 展示：规则结论为准；旧 avg_awake_count 检查过渡期保留为 OR 兜底
    fluc = by_key.get("intervention")
    if fluc is not None and fluc.visible:
      report.intervention.visible = True
    stats = compute_recent_sleep_stats(profile, days=7)
    if not stats.get("avg_awake_count"):
      report.intervention.visible = False
    return report

  @staticmethod
  def explore_text_modules(profile: UserProfile, language: str) -> dict:
    """Current-night rule text, optionally polished by matching stored reports.

    Only documented text fields may be overlaid; scores/dates always come from
    the current data. This read path never calls the LLM or changes the profile.
    """
    import insight_rules as ir
    profile = profile.model_copy(deep=True)
    state, base, conclusions = ir.build_night_conclusions(profile, language)
    by_key = {c.key: c for c in conclusions}
    edu = ir.micro_education(profile, language)
    advice = ir.rule_advice(profile, base, state, conclusions, language)
    modules = {
      "header_summary": {"intro_text": by_key["greeting"].text, "intro_detail_text": edu.text},
      "onset_efficiency": {"label": by_key["onset"].title, "description": by_key["onset"].text},
      "sleep_structure": {"label": by_key["architecture"].title, "description": by_key["architecture"].text},
      "night_fluctuation": {"label": by_key["intervention"].title, "description": by_key["intervention"].text},
      "scene_preference": {"description": by_key["scene_preference"].text},
      "sleep_advice": {"description": advice.text or edu.text},
    }
    date = base.today.isoformat()
    fingerprint = explore_input_fingerprint(profile, language)
    insight = profile.sleep_insight
    if insight and _llm_copy_current(profile, insight) and insight.date == date and insight.language == language \
        and insight.input_fingerprint == fingerprint:
      for key, target, title_field, text_field in (
        ("greeting", "header_summary", None, "intro_text"),
        ("onset", "onset_efficiency", "label", "description"),
        ("architecture", "sleep_structure", "label", "description"),
        ("intervention", "night_fluctuation", "label", "description"),
        ("scene_preference", "scene_preference", None, "description"),
        ("micro_education", "header_summary", None, "intro_detail_text"),
      ):
        item = getattr(insight, key, None)
        if item is None or not item.visible:
          continue
        if item.content:
          modules[target][text_field] = item.content
        if title_field and item.title:
          modules[target][title_field] = item.title
    # Newest matching Explore report takes precedence over the legacy insight.
    for report in reversed(profile.analysis_reports.get("analysis_explore", []) or []):
      if not _llm_copy_current(profile, report) or report.date != date or report.start_date is not None or report.language != language \
          or report.input_fingerprint != fingerprint:
        continue
      for key, fields in modules.items():
        values = report.modules.get(key)
        if not isinstance(values, dict):
          continue
        for field in fields:
          value = values.get(field)
          if isinstance(value, str) and value.strip():
            fields[field] = value
      break
    return modules

  @staticmethod
  def period_text_modules(profile: UserProfile, language: str, timezone: str,
                          start: str, end: str, days: int, onset: Optional[dict] = None) -> dict:
    """Use the numeric response's effective window for both rules and stored text."""
    import insight_rules as ir
    base = ir.compute_baselines(profile, _resolve_tz(timezone))
    trend = ir.rule_trend(profile, base, language, days, start_date=start, end_date=end)
    modules = {"sleep_trends": {"body": trend.title if trend.text else "", "description": trend.text}}
    if days == 30 and onset:
      names = onset.get("scenario_list") or []
      minutes = onset.get("avg_onset_minutes")
      parts = []
      lang = _fallback_lang(language)
      if names:
        scenes = ", ".join(names)
        parts.append({
          "zh-Hans": f"本周期使用最多的场景为：{scenes}。",
          "zh-Hant": f"本週期使用最多的場景為：{scenes}。",
          "en": f"The most-used scenes in this period were: {scenes}.",
        }[lang])
      if minutes is not None:
        parts.append({
          "zh-Hans": f"有入睡用时记录的夜晚平均入睡用时为 {minutes} 分钟。",
          "zh-Hant": f"有入睡用時記錄的夜晚平均入睡用時為 {minutes} 分鐘。",
          "en": f"Average sleep onset was {minutes} minutes on nights with onset data.",
        }[lang])
      modules["onset_efficiency"] = {"description": " ".join(parts)}
    request_type = "analysis_sleep_week" if days == 7 else "analysis_sleep_month"
    fingerprint = explore_input_fingerprint(profile, language)
    for report in reversed(profile.analysis_reports.get(request_type, []) or []):
      if report.start_date != start or report.end_date != end or report.language != language:
        continue
      if not _llm_copy_current(profile, report) or report.input_fingerprint != fingerprint:
        continue
      for key, fields in modules.items():
        values = report.modules.get(key)
        if not isinstance(values, dict):
          continue
        for field in fields:
          value = values.get(field)
          if isinstance(value, str) and value.strip():
            fields[field] = value
      break
    if days == 7:
      now = int(time.time())
      for item in reversed(profile.weekly_sleep_copy):
        if (item.language == language and item.summary and item.summary_facts == trend.text
            and now - WEEK_SECONDS < item.attempted_at <= now
            and datetime.datetime.fromtimestamp(item.latest_night, base.tz).date().isoformat() == end
            and recent_sleep_night(profile, now)):
          modules["sleep_trends"]["description"] = item.summary
          break
    return modules

  @staticmethod
  def _analysis_specs(tz_name: Optional[str] = None, profile: Optional[UserProfile] = None) -> list:
    """5 个分析能力的当前周期定义：(request_type, start_date, end_date, date, modules)。

    日级能力 start_date/end_date 为 None、date=锚定日；周/月带起止日期。
    周期锚定「最近有效时间」：最近一条有效夜晚的归日日期（按画像最近请求时区，
    缺省 UTC），无有效夜回退今日——与每日触发门同口径。
    """
    import insight_rules as ir  # 延迟 import 避免顶层循环依赖
    tz = _resolve_tz(tz_name)
    today = ir.anchor_date(profile, tz)
    today_str = today.isoformat()
    week_start = (today - datetime.timedelta(days=6)).isoformat()
    month_start = (today - datetime.timedelta(days=29)).isoformat()
    return [
      ("analysis_overview", None, None, today_str, []),
      ("analysis_sleep_day", None, None, today_str, []),
      ("analysis_explore", None, None, today_str, [
        "header_summary", "score_summary", "insight_overview", "onset_efficiency",
        "sleep_structure", "night_fluctuation", "scene_preference", "sleep_advice",
      ]),
      ("analysis_sleep_week", week_start, today_str, today_str, []),
      ("analysis_sleep_month", month_start, today_str, today_str, []),
    ]

  @staticmethod
  def _upsert_analysis_report(reports: list, report: AnalysisTextReport, retention: int) -> list:
    """按周期 upsert（同周期替换），按日期排序并裁剪到保留条数。"""
    def same_period(r: AnalysisTextReport) -> bool:
      if report.start_date is not None:
        return r.start_date == report.start_date and r.end_date == report.end_date
      return r.date == report.date and r.start_date is None

    kept = [r for r in reports if not same_period(r)]
    kept.append(report)
    kept.sort(key=lambda r: (r.end_date or r.date, r.generated_at))
    return kept[-retention:]

  def calc_analysis_reports(self, uid: str, profile: UserProfile, language: Optional[str] = None,
                            force: bool = False, *, allow_online: bool = True) -> Optional[dict]:
    """异步生成 5 个分析能力的当前周期文案报告，返回更新后的 analysis_reports。

    在 update_profile 的后台 LLM 更新中调用；/analysis 请求时只读库。
    当前周期已有报告则复用（每周期每能力至多一次 LLM 调用）。
    默认使用账号语言；周期日期按画像最近请求时区（缺省 UTC）。
    LLM 不可用或全部失败时返回 None（调用方保留旧数据）。
    """
    language = normalize_language(language) if language else _profile_language(profile)
    tz_name = profile.last_request_timezone
    existing = profile.analysis_reports or {}
    reports: dict = {key: list(existing.get(key) or []) for key in ANALYSIS_REPORT_KEYS}
    now = int(time.time())
    changed = False
    specs = self._analysis_specs(tz_name, profile)

    def _current_report(request_type: str, start_date, end_date, date) -> Optional[AnalysisTextReport]:
      for r in reports[request_type]:
        if start_date is not None:
          if r.start_date == start_date and r.end_date == end_date:
            return r
        elif r.date == date and r.start_date is None:
          return r
      return None

    if not profile.sleep_data:
      # 零睡眠记录：为缺失的当前周期 upsert 模板兜底报告（llm_used=False），不调用 LLM。
      # 幂等只补缺；兜底报告语言漂移则按新语言重建（模板零成本，切语言即时生效）；
      # 数据到达后由下方分支替换为真实报告。
      for request_type, start_date, end_date, date, _m in specs:
        current = _current_report(request_type, start_date, end_date, date)
        if current is not None and current.language == _fallback_lang(language):
          continue
        report = build_fallback_report(
          request_type, profile, language,
          date=date, start_date=start_date, end_date=end_date, now=now,
        )
        reports[request_type] = self._upsert_analysis_report(
          reports[request_type], report, ANALYSIS_REPORT_RETENTION[request_type],
        )
        changed = True
      return reports if changed else None

    # ── 规则引擎：结构化结论（LLM 不可用时模板报告立即可用，llm_used=False）──
    import insight_rules as ir
    tz = _resolve_tz(profile.last_request_timezone)
    data_state = ir.compute_data_state(profile, tz)
    base = ir.compute_baselines(profile, tz)
    _, _, night_conclusions = ir.build_night_conclusions(profile, language)
    mem = ir.insight_memory(profile)
    today = base.today

    # 规则结论 → 报告 modules 的映射（结论 key → (模块, 标题字段, 正文字段)）
    _POLISH_MAP = {
      "analysis_overview": {"home_summary": ("sleep_insight", "title", "description")},
      "analysis_sleep_week": {"trend7": ("sleep_trends", "body", "description")},
      "analysis_sleep_month": {"trend30": ("sleep_trends", "body", "description")},
      "analysis_explore": {
        "greeting": ("header_summary", None, "intro_text"),
        "onset": ("onset_efficiency", "label", "description"),
        "architecture": ("sleep_structure", "label", "description"),
        "intervention": ("night_fluctuation", "label", "description"),
        "scene_preference": ("scene_preference", None, "description"),
        "advice": ("sleep_advice", None, "description"),
      },
    }

    def _rule_group(request_type: str):
      """返回 (该类型的规则结论列表, modules dict)；日视图无规则 → None。"""
      by_key = {c.key: c for c in night_conclusions}
      if request_type == "analysis_sleep_day":
        return [], ir.build_sleep_day_modules(profile, base, language)
      if request_type == "analysis_overview":
        home = ir.rule_home_summary(night_conclusions, mem, language, today)
        return [home], {"sleep_insight": {"title": home.title, "description": home.text}}
      if request_type == "analysis_sleep_week":
        t = ir.rule_trend(profile, base, language, 7)
        return [t], {"sleep_trends": {"body": t.title, "description": t.text}}
      if request_type == "analysis_sleep_month":
        t = ir.rule_trend(profile, base, language, 30)
        return [t], {"sleep_trends": {"body": t.title, "description": t.text}}
      if request_type == "analysis_explore":
        adv = ir.rule_advice(profile, base, data_state, night_conclusions, language)
        modules = {
          "header_summary": {"intro_text": by_key["greeting"].text, "intro_detail_text": ""},
          "onset_efficiency": {"label": by_key["onset"].title, "description": by_key["onset"].text},
          "sleep_structure": {"label": by_key["architecture"].title, "description": by_key["architecture"].text},
          "night_fluctuation": {"label": by_key["intervention"].title, "description": by_key["intervention"].text},
          "scene_preference": {"description": by_key["scene_preference"].text},
          "sleep_advice": {"description": adv.text},
        }
        return [*night_conclusions, adv], modules
      return None, None  # 未配置规则模板的类型才允许进入旧 LLM 路径

    llm_on = bool(allow_online and self.llm and self.llm.enabled)

    for request_type, start_date, end_date, date, modules in specs:
      # Reuse current facts during the provider cooldown, including rule reports.
      current = _current_report(request_type, start_date, end_date, date)
      last_attempt = _last_attempt(reports[request_type], language)
      allow_polish = llm_on and request_type != "analysis_sleep_day" and (force or now - last_attempt >= WEEK_SECONDS)
      if not force and current is not None and current.language == language \
          and current.input_fingerprint == explore_input_fingerprint(profile, language) \
          and (current.llm_used or not allow_polish):
        continue

      rule_conclusions, rule_modules = _rule_group(request_type)
      if rule_modules is None:
        # ── 日视图：沿用 LLM 自由生成（本阶段无对应规则）──
        if not allow_polish:
          continue
        class _FakeData:
          pass
        fake = _FakeData()
        fake.date = date
        fake.start_date = start_date
        fake.end_date = end_date
        fake.language = language
        fake.modules = modules
        ctx = extract_sleep_context(profile, fake)
        ctx["recent_copy"] = recent_copy(profile, language, now)
        try:
          llm_result = self.llm.generate_sync(request_type, ctx, language, modules)
        except Exception as e:
          logging.error(f"analysis report generation failed for {request_type}: {e}")
          continue
        if not llm_result:
          continue
        report = AnalysisTextReport(
          request_type=request_type, date=date, start_date=start_date, end_date=end_date,
          language=language, generated_at=now, llm_used=True, modules=llm_result,
          input_fingerprint=explore_input_fingerprint(profile, language),
        )
        reports[request_type] = self._upsert_analysis_report(
          reports[request_type], report, ANALYSIS_REPORT_RETENTION[request_type])
        changed = True
        continue

      # ── 规则模板报告（兜底，llm_used=False，先 upsert 保证可用）──
      report = AnalysisTextReport(
        request_type=request_type, date=date, start_date=start_date, end_date=end_date,
        language=language, generated_at=now, llm_used=False, modules=rule_modules,
        input_fingerprint=explore_input_fingerprint(profile, language),
        llm_attempted_at=last_attempt or None,
      )

      # ── LLM 润色（可选）：只重写文本字段，校验失败保留模板 ──
      if allow_polish and rule_conclusions:
        class _FakeData:
          pass
        fake = _FakeData()
        fake.date = date
        fake.start_date = start_date
        fake.end_date = end_date
        fake.language = language
        fake.modules = modules
        ctx = extract_sleep_context(profile, fake)
        ctx["conclusions"] = [c.to_llm_dict() for c in rule_conclusions]
        ctx.update(_copy_context(uid, profile, rule_conclusions, language, now))
        report.llm_attempted_at = now
        try:
          llm_result = self.llm.generate_sync("insight_polish", ctx, language, modules)
        except Exception as e:
          logging.error(f"insight polish failed for {request_type}: {e}")
          llm_result = None
        if llm_result and _polish_output_ok(llm_result, rule_conclusions, language, ctx["approved_text_variants"]):
          polish_map = _POLISH_MAP.get(request_type, {})
          for c in rule_conclusions:
            entry = polish_map.get(c.key)
            m = llm_result.get(c.key) or {}
            if not entry or not isinstance(m, dict):
              continue
            mod_key, title_field, text_field = entry
            mod = report.modules.get(mod_key) or {}
            if title_field and m.get("title"):
              mod[title_field] = m["title"]
            if m.get("text"):
              mod[text_field] = m["text"]
            report.modules[mod_key] = mod
          report.llm_used = True
        elif llm_result:
          logging.info(f"insight polish rejected for {request_type}, keeping rule templates")

      reports[request_type] = self._upsert_analysis_report(
        reports[request_type], report, ANALYSIS_REPORT_RETENTION[request_type])
      changed = True

    if changed:
      # 长期记忆：建议历史（7 天同类去重依据）+ 昨日首页主题（避免连续重复）。
      # 直接从规则函数重算（本调用内记忆尚未更新，结果与刚 upsert 的报告一致）
      adv_c = ir.rule_advice(profile, base, data_state, night_conclusions, language)
      home_c = ir.rule_home_summary(night_conclusions, mem, language, today)
      ir.record_generation_memory(
        profile, advice_types=adv_c.advice_types, home_theme=home_c.home_theme or None,
        date_str=today.isoformat(), now=now)

    return reports if changed else None

  def ensure_fallback_content(self, uid: str, profile: UserProfile) -> bool:
    """读路径（/analysis）零睡眠记录用户：即时补齐缺失的兜底内容（模板，无 LLM 成本），
    让首次请求就能见到建议；有真实数据后由 calc_* 的 LLM 分支自然替换。

    补齐缺失或语言不匹配的内容。返回是否有改动（调用方决定是否落库）。
    """
    if profile.sleep_data:
      return False
    changed = False
    insight = self.calc_sleep_insight(uid, profile)
    if insight is not None and insight is not profile.sleep_insight:
      profile.sleep_insight = insight
      changed = True
    reports = self.calc_analysis_reports(uid, profile)
    if reports is not None:
      profile.analysis_reports = reports
      changed = True
    return changed

  @staticmethod
  def _report_window_fresh(request_type: str, report: AnalysisTextReport, today: datetime.date) -> bool:
    """报告周期的新鲜度门（与 analysis_builders 同口径，today 传 anchor 锚定日）：

    天级（overview/day/explore，按 date）与周级（按 end_date）：最近 7 天内（差 ≤6）；
    月级按 start_date：最多 30 天前（差 ≤29）。超窗报告不合并——
    报告日期对齐有效夜后新鲜度自然成立，过期文案不得盖到骨架上。
    """
    if request_type == "analysis_sleep_month":
      ref, limit = report.start_date, 30
    elif report.end_date is not None:
      ref, limit = report.end_date, 7
    else:
      ref, limit = report.date, 7
    try:
      ref_date = datetime.date.fromisoformat(ref)
    except (TypeError, ValueError):
      return False
    return (today - ref_date).days < limit

  @staticmethod
  def _find_analysis_report(
    profile: Optional[UserProfile],
    request_type: str,
    date: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
  ) -> Optional[AnalysisTextReport]:
    """按周期精确查找库存报告；未命中时，若最新一条仍属当前周期则回退到它。"""
    if not profile or not profile.analysis_reports:
      return None
    reports = profile.analysis_reports.get(request_type) or []
    if not reports:
      return None

    import insight_rules as ir  # 延迟 import 避免顶层循环依赖
    tz = _resolve_tz(getattr(profile, "last_request_timezone", None))
    today = ir.anchor_date(profile, tz)

    def _fresh(r: AnalysisTextReport) -> bool:
      if not _llm_copy_current(profile, r) or not AnalysisContentService._report_window_fresh(request_type, r, today):
        return False
      if profile.sleep_data and r.input_fingerprint != explore_input_fingerprint(profile, r.language):
        return False
      return True

    for r in reversed(reports):
      if start_date is not None or end_date is not None:
        if r.start_date == start_date and r.end_date == end_date:
          return r if _fresh(r) else None
      elif date is not None and r.date == date and r.start_date is None:
        return r if _fresh(r) else None

    # 日视图特判：骨架永远展示最新一夜（最近有效夜），文案应与同一夜对齐。
    # 生成只在新夜晚到达时触发，用户停戴后请求日期会漂离报告日期——
    # 若最新日报告覆盖的正是最新一夜，合并它，否则骨架有数值但文案全空。
    # 报告日期 < 最新夜晚（新夜未分析）仍拒绝，交给懒触发生成；
    # 夜晚与报告同样受 7 天新鲜度门限制（相对 anchor，停戴超期锚定最后一夜）。
    if request_type == "analysis_sleep_day" and profile.sleep_data:
      newest_ts = max(
        (r.timestamp for r in profile.sleep_data if r.timestamp), default=None,
      )
      if newest_ts is not None:
        newest_night = datetime.datetime.fromtimestamp(newest_ts, tz).date().isoformat()
        for r in reversed(reports):
          if r.start_date is None and r.date == newest_night:
            return r if _fresh(r) else None

    # 回退：请求的是当前周期（与生成时口径一致），直接用最新一条
    profile_tz = getattr(profile, "last_request_timezone", None)
    current = {
      rt: (s, e, d)
      for rt, s, e, d, _m in AnalysisContentService._analysis_specs(profile_tz, profile)
    }
    if request_type in current:
      c_start, c_end, c_date = current[request_type]
      is_current_period = (
        (start_date is not None and start_date == c_start and end_date == c_end)
        or (start_date is None and end_date is None and (date is None or date == c_date))
      )
      if is_current_period:
        latest = reports[-1]
        # 报告自身也必须属于当前周期：否则过期的兜底报告会盖住最新骨架
        # （如 9/2 的请求合并进 8/21 生成的"还没有睡眠数据"兜底文案）
        if latest.start_date is not None:
          if latest.start_date == c_start and latest.end_date == c_end:
            return latest if _fresh(latest) else None
        elif latest.date == c_date:
          return latest if _fresh(latest) else None
    return None

  @staticmethod
  def _visible_insight_dict(profile: Optional[UserProfile]) -> Optional[dict]:
    """返回过滤掉 visible=False 模块后的 6 模块洞察报告 dict；无报告返回 None。

    有睡眠数据时，旧日期报告以当前夜规则文案临时替代；其余受 7 天新鲜度门限制。
    停戴用户锚定最后一夜，新鲜度自然成立；零数据兜底报告仍按 today 判定。
    """
    report = profile.sleep_insight if profile else None
    if report is None:
      return None
    import insight_rules as ir  # 延迟 import 避免顶层循环依赖
    tz = _resolve_tz(getattr(profile, "last_request_timezone", None))
    today = ir.anchor_date(profile, tz)
    language = _profile_language(profile)
    if profile.sleep_data and (not _llm_copy_current(profile, report) or report.date != today.isoformat() or
                               report.language != language or
                               report.input_fingerprint != explore_input_fingerprint(profile, language)):
      # 后台报告尚未更新：用当前画像生成同一夜的规则文案，不调用 LLM、不修改库存。
      current_profile = profile.model_copy(update={"sleep_insight": None})
      report = AnalysisContentService(lambda: None).calc_sleep_insight("", current_profile)
      if report is None:
        return None
    try:
      if (today - datetime.date.fromisoformat(report.date)).days >= 7:
        return None
    except (TypeError, ValueError):
      return None
    data = report.model_dump(mode="json")
    for key, _mid in AnalysisContentService._INSIGHT_MODULE_KEYS:
      module = data.get(key)
      if isinstance(module, dict) and module.get("visible") is False:
        data.pop(key)
    return data
