"""Build recommendations from a loaded profile and the shared trending chart."""

from typing import Literal

from content_tags import canonical_cmd, catalog_by_command
from playback_service import from_records, preference
from trending_repository import TrendingRepository


class RecommendationService:
    def __init__(self):
        self.trending = TrendingRepository()

    def query(self, profile, *, category: Literal["smart", "preference", "trending"], limit: int):
        if category == "trending":
            result = self.trending.get()
        elif category == "preference":
            state = from_records(profile.mindora_record)
            items = preference(state)
            result = {
                "revision": state["fingerprint"],
                "generated_at": state["generated_at"],
                "window_days": 30,
                "items": items,
                "status": "available" if items else "insufficient_history",
            }
        else:
            items = [
                {"cmd": canonical_cmd(scenario.stages[0].cmd_name),
                 "scenario": scenario.model_dump(mode="json")}
                for scenario in profile.standard_sop_reco
                if scenario.stages and scenario.stages[0].cmd_name
            ]
            result = {
                "revision": profile.revision,
                "generated_at": (profile.sop_recommendation_details or {}).get("generated_at"),
                "status": "available" if profile.standard_sop_reco else "pending",
                "items": items,
            }
        catalog = catalog_by_command()
        items = [item for item in result["items"] if item["cmd"] in catalog][:limit]
        return {**result, "category": category, "items": items}
