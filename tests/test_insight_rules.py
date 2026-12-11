"""tests/test_insight_rules.py — 洞察规则引擎单元测试。

用法（无需 pytest）：
  PYTHONPATH=/tmp/mindora_test_deps python tests/test_insight_rules.py
或：
  pytest tests/test_insight_rules.py
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from user_profile import UserProfile, SleepResult, SleepElement  # noqa: E402
import insight_rules as ir  # noqa: E402

TZ = ir.resolve_tz("Asia/Shanghai")
NOW = datetime.datetime.now(TZ)
TODAY = NOW.date()


def make_night(days_ago, *, onset=None, quality=70.0, stages=None,
               hr=None, rr=None, hr_min=None, hr_max=None, resp_var=None,
               first_sleep="23:30"):
    """构造一晚合成睡眠记录。stages: [(sleep_type, duration_min), ...]"""
    ts = int(datetime.datetime.combine(TODAY - datetime.timedelta(days=days_ago),
                                       datetime.time(7, 0), tzinfo=TZ).timestamp())
    sleep_status = []
    t = ts - 7 * 3600  # 23:00 左右开始
    for stype, dur in (stages or [("awake", 20), ("core", 120), ("deep", 60), ("rem", 40), ("core", 100)]):
        sleep_status.append(SleepElement(start_time=t, duration=dur, sleep_type=stype))
        t += int(dur * 60)
    return SleepResult(
        timestamp=ts, sleep_quality=quality, onset=onset,
        first_sleep_time=first_sleep if onset is not None else None,
        hr_before_sleep=hr, rr_before_sleep=rr,
        hr_min=hr_min, hr_max=hr_max, respiratory_var=resp_var,
        sleep_status=sleep_status,
    )


def make_profile(nights, plays=None, sleep_plan=None):
    prof = UserProfile()
    prof.last_request_timezone = "Asia/Shanghai"
    prof.sleep_data = list(nights)
    if plays:
        prof.mindora_record = plays
    if sleep_plan:
        prof.sleep_plan = sleep_plan
    return prof


def scene_plays(days_ago_list, scene="sleep.scene.cocos_island_moonlight"):
    return {scene: [[int(datetime.datetime.combine(TODAY - datetime.timedelta(days=d), datetime.time(21, 0), tzinfo=TZ).timestamp()), 300]
                    for d in days_ago_list]}


PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}")


print("== compute_data_state ==")
check("0 晚 → empty", ir.compute_data_state(make_profile([]), TZ) == "empty")
check("1 晚 → single_night", ir.compute_data_state(make_profile([make_night(0)]), TZ) == "single_night")
check("4 晚(7天内) → baseline7_ready",
      ir.compute_data_state(make_profile([make_night(i) for i in range(4)]), TZ) == "baseline7_ready")
p15 = make_profile([make_night(i) for i in range(15)])
check("15 晚 → baseline30_ready", ir.compute_data_state(p15, TZ) == "baseline30_ready")

print("== rule_onset 边界 ==")
# 基线 4 晚 onset=20，昨晚 17 → delta=-3 → faster
nights = [make_night(i + 1, onset=20, quality=70) for i in range(4)]
base_profile = make_profile(nights + [make_night(0, onset=17)])
_, base, concl = ir.build_night_conclusions(base_profile, "zh-Hans")
onset_c = next(c for c in concl if c.key == "onset")
check("delta=-3 → faster", onset_c.state == "faster")
base_profile2 = make_profile(nights + [make_night(0, onset=22)])
_, _, concl2 = ir.build_night_conclusions(base_profile2, "zh-Hans")
check("delta=+2 → stable", next(c for c in concl2 if c.key == "onset").state == "stable")
base_profile3 = make_profile(nights + [make_night(0, onset=24)])
_, _, concl3 = ir.build_night_conclusions(base_profile3, "zh-Hans")
check("delta=+4 → slower", next(c for c in concl3 if c.key == "onset").state == "slower")
# onset None → 不可测文案
p_no_sol = make_profile(nights + [make_night(0, onset=None)])
_, _, concl4 = ir.build_night_conclusions(p_no_sol, "zh-Hans")
check("onset None → facts_only", next(c for c in concl4 if c.key == "onset").facts_only)

print("== rule_structure 分类 ==")
def stage_night(days_ago, deep=60, rem=40, core=220, awake=10):
    return make_night(days_ago, stages=[("awake", 20), ("core", core), ("deep", deep), ("rem", rem), ("awake", awake), ("core", 40)])

base_nights = [stage_night(i + 1) for i in range(4)]
# 昨晚深睡 +50%（60→90，Δ=50%>40%，仅 1 项 → mild）
p_mild = make_profile(base_nights + [stage_night(0, deep=90)])
_, _, c_mild = ir.build_night_conclusions(p_mild, "zh-Hans")
check("1 项 >40% → mild_change",
      next(c for c in c_mild if c.key == "architecture").state == "mild_change")
# 昨晚深睡 100(Δ67%) + REM 60(Δ50%) → marked
p_marked = make_profile(base_nights + [stage_night(0, deep=100, rem=60)])
_, _, c_marked = ir.build_night_conclusions(p_marked, "zh-Hans")
check("2 项 >40% → marked_change",
      next(c for c in c_marked if c.key == "architecture").state == "marked_change")
# 全部接近 → near_normal
p_norm = make_profile(base_nights + [stage_night(0, deep=62, rem=42)])
_, _, c_norm = ir.build_night_conclusions(p_norm, "zh-Hans")
check("全部 ≤20% → near_normal",
      next(c for c in c_norm if c.key == "architecture").state == "near_normal")
# 基线 <4 晚 → facts_only
p_few = make_profile([stage_night(1), stage_night(0, deep=120)])
_, _, c_few = ir.build_night_conclusions(p_few, "zh-Hans")
check("基线<4晚 → facts_only", next(c for c in c_few if c.key == "architecture").facts_only)

print("== rule_fluctuation 事件数 ==")
def fluc_night(days_ago, awake_segs):
    stages = [("core", 100)]
    for dur in awake_segs:
        stages.append(("awake", dur))
        stages.append(("core", 60))
    return make_night(days_ago, stages=stages)

p_stable = make_profile([fluc_night(0, [])])
_, _, c_st = ir.build_night_conclusions(p_stable, "zh-Hans")
fl = next(c for c in c_st if c.key == "intervention")
check("0 事件 → stable_night", fl.state == "stable_night")
p_many = make_profile([fluc_night(0, [4, 2, 1.5, 2.5, 3, 2])])
_, _, c_mn = ir.build_night_conclusions(p_many, "zh-Hans")
fl2 = next(c for c in c_mn if c.key == "intervention")
check("≥3 事件 → 汇总且最多展开 3 条", fl2.state == "frequent_events" and fl2.text.count("一次觉醒") == 3)
check("禁用词不出现在输出", all(t not in fl2.text for t in ("有效", "焦虑", "失眠")))

print("== rule_scene 关联门槛 ==")
n5 = [make_night(i + 1, onset=20, quality=75) for i in range(5)]
# 每晚睡前 21:00 使用场景（16h 回溯内）
plays = scene_plays([0, 1, 2, 3, 4])
p_scene = make_profile(n5 + [make_night(0, onset=18, quality=80)], plays=plays)
_, _, c_sc = ir.build_night_conclusions(p_scene, "zh-Hans")
sc = next(c for c in c_sc if c.key == "scene_preference")
check("≥2 晚归因 → association", sc.state == "association" and "平均睡眠评分" in sc.text)
# 只用 1 晚（前一晚使用，昨晚归因得上但样本不足）→ preference
plays1 = scene_plays([1])
p_scene1 = make_profile(n5 + [make_night(0, onset=18)], plays=plays1)
_, _, c_sc1 = ir.build_night_conclusions(p_scene1, "zh-Hans")
sc1 = next(c for c in c_sc1 if c.key == "scene_preference")
check("1 晚 → preference", sc1.state == "preference")

print("== rule_advice 7 天去重 ==")
p_adv = make_profile([fluc_night(0, [4, 2, 3.5])])
_, base_a, concl_a = ir.build_night_conclusions(p_adv, "zh-Hans")
mem = ir.insight_memory(p_adv)
mem["advice_history"] = [{"type": "advice_fluctuation_winddown", "date": (TODAY - datetime.timedelta(days=6)).isoformat()}]
adv = ir.rule_advice(p_adv, base_a, "baseline7_ready", concl_a, "zh-Hans")
check("6 天前给过同类建议 → 去重后不再给", "advice_fluctuation_winddown" not in adv.advice_types)
mem["advice_history"] = [{"type": "advice_fluctuation_winddown", "date": (TODAY - datetime.timedelta(days=8)).isoformat()}]
adv2 = ir.rule_advice(p_adv, base_a, "baseline7_ready", concl_a, "zh-Hans")
check("8 天前 → 冷却已过可再给", "advice_fluctuation_winddown" in adv2.advice_types)
# 数据不足 → 只给记录建议
adv3 = ir.rule_advice(p_adv, base_a, "single_night", concl_a, "zh-Hans")
check("single_night → 只给继续记录建议", adv3.advice_types == ["advice_record_more"])

print("== rule_home_summary 排序与主题冷却 ==")
# fluctuation 幅度最大，应被选为首页摘要
hs = ir.rule_home_summary(concl_a, {"last_home_theme": None}, "zh-Hans", TODAY)
check("选幅度最大的波动主题", hs.theme == "fluctuation")
hs2 = ir.rule_home_summary(concl_a, {"last_home_theme": "fluctuation", "last_home_date": TODAY.isoformat()}, "zh-Hans", TODAY)
check("昨日同主题 → 换主题", hs2.theme != "fluctuation" and hs2.visible)

print("== rule_trend ==")
# 前 7 天 TST 8h，近 7 天 TST 5h → delta -3h，超阈值
def tst_night(days_ago, tib_min):
    return make_night(days_ago, stages=[("awake", 20), ("core", tib_min - 20)])
n_prev = [tst_night(i + 7, 480) for i in range(7)]
n_cur = [tst_night(i + 1, 300) for i in range(7)] + [tst_night(0, 300)]
p_tr = make_profile(n_prev + n_cur)
tz2 = ir.resolve_tz("Asia/Shanghai")
base_tr = ir.compute_baselines(p_tr, tz2)
t7 = ir.rule_trend(p_tr, base_tr, "zh-Hans", 7)
check("TST 下降超阈值 → 出现在趋势里", "总睡眠时长" in t7.text and "减少" in t7.text)
t30 = ir.rule_trend(p_tr, base_tr, "zh-Hans", 30)
check("30 天前一窗口不足 → 分布描述", t30.state == "distribution_only" and "有效夜晚" in t30.text)

print("== 圆周均值 ==")
check("23:50 + 00:10 → 00:00", ir._circular_mean_hhmm(["23:50", "00:10"]) == "00:00")
check("空列表 → None", ir._circular_mean_hhmm([]) is None)

print("== compute_insight_indices ==")
n_base = [make_night(i + 1, onset=20, quality=75, hr=60, rr=14, hr_min=55, hr_max=75, resp_var=10) for i in range(5)]
p_idx = make_profile(n_base + [make_night(0, onset=25, quality=70, hr=63, rr=14.5, hr_min=56, hr_max=78, resp_var=12)])
base_i = ir.compute_baselines(p_idx, TZ)
idx = ir.compute_insight_indices(p_idx, base_i)
check("三指数都在 0-100", all(idx[k] is None or 0 <= idx[k] <= 100
                              for k in ("onset_index", "structure_index", "stability_index")))
check("onset_index 已计算", idx["onset_index"] is not None)
# 缺 RR → 归一化后仍可用
n_base2 = [make_night(i + 1, onset=20, quality=75, hr=60, rr=None) for i in range(5)]
p_idx2 = make_profile(n_base2 + [make_night(0, onset=25, quality=70, hr=63, rr=None)])
idx2 = ir.compute_insight_indices(p_idx2, ir.compute_baselines(p_idx2, TZ))
check("缺失子分归一化", idx2["onset_index"] is not None)

print("== render 变量校验与语言降级 ==")
try:
    ir.render("onset_faster", {"delta": 3}, "zh-Hans")
    check("缺变量应抛异常", False)
except ir.TemplateRenderError:
    check("缺变量抛 TemplateRenderError", True)
check("fr 降级英文", ir._t("title_onset_faster", "fr") == "Faster onset")
check("zh-Hant 命中", ir._t("title_onset_faster", "zh-Hant") == "入睡較快")

print("== insight_memory 去重写入 ==")
p_mem = make_profile([make_night(0)])
ir.record_generation_memory(p_mem, advice_types=["a1"], home_theme="onset", date_str="2026-09-04", now=1)
ir.record_generation_memory(p_mem, advice_types=["a1"], home_theme="onset", date_str="2026-09-04", now=2)
hist = p_mem.sleep_analysis["insight_memory"]["advice_history"]
check("同日同类型不重复记录", len(hist) == 1)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
