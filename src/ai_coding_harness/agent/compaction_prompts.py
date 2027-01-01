"""Role-specific, packaged working-context prompt assets."""

from functools import lru_cache
from importlib.resources import files


@lru_cache(maxsize=4)
def role_summary_prompt(agent: str) -> str:
    role = agent if agent in {"coder", "planner", "reviewer"} else "main"
    return files("ai_coding_harness.agent").joinpath("compaction_prompts", role + ".md").read_text(
        encoding="utf-8",
    ).strip()
