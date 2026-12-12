"""Repository, sandbox, and memory paths shared by prompts and runtime code."""

import os
from pathlib import Path


def _project_root() -> Path:
    if override := os.environ.get("HARNESS_PROJECT_ROOT"):
        return Path(override).expanduser().resolve()
    cwd = Path.cwd()
    if (cwd / "config" / "model_providers.toml").is_file():
        return cwd
    for parent in Path(__file__).resolve().parents:
        if (parent / "config" / "model_providers.toml").is_file():
            return parent
    return cwd


ROOT_DIR = _project_root()
OUTPUT_STYLE_FILE = "adhd/AGENT.md"
ENV_FILE = ".env"

SANDBOX_ROOT = "/ai_coding"
SANDBOX_PROJECT_DIR = f"{SANDBOX_ROOT}/project"
SANDBOX_POLICIES_DIR = f"{SANDBOX_ROOT}/policies"
SANDBOX_SKILLS_DIR = f"{SANDBOX_ROOT}/skills"
SANDBOX_OUTPUT_DIR = f"{SANDBOX_ROOT}/output"
SANDBOX_REVIEW_DIR = f"{SANDBOX_ROOT}/review"
SANDBOX_TMP_DIR = f"{SANDBOX_ROOT}/tmp"
SANDBOX_SECRETS_DIR = f"{SANDBOX_ROOT}/.secrets"
SANDBOX_MAVEN_CACHE_DIR = f"{SANDBOX_ROOT}/.m2"
SANDBOX_MAVEN_REPOSITORY = f"{SANDBOX_MAVEN_CACHE_DIR}/repository"
SANDBOX_EVIDENCE_LEDGER = f"{SANDBOX_TMP_DIR}/evidence-ledger.md"
SYSTEM_TMP_DIR = "/tmp"
MAVEN_SETTINGS_FILE = "settings.xml"

# Filenames relative to the sandbox's policy directory.
GO_STYLE_FILE = "go-style.md"
GO_DECISIONS_FILE = "go-decisions.md"
GO_BEST_PRACTICES_FILE = "go-best-practices.md"
JAVA_STYLE_FILE = "java-style.md"
JAVASCRIPT_STYLE_FILE = "js-style.md"
TYPESCRIPT_STYLE_FILE = "ts-style.md"
PYTHON_STYLE_FILE = "python-style.md"
REPO_MEMORY_TEMPLATE_FILE = "repo-memory-template.md"

MEMORIES_PREFIX = "/memories/"
# Keep the literal variable names used in the model-facing repository path.
MEMORY_REPO_PATH_TEMPLATE = MEMORIES_PREFIX + "${platform}/${owner}/${repo_name}/"
MEMORY_INDEX_PATH_TEMPLATE = f"{MEMORY_REPO_PATH_TEMPLATE}index.md"
MEMORY_GAPS_PATH = "working/gaps.md"
MEMORY_RISKS_PATH = "working/risks.md"
MEMORY_DECISION_PATH_TEMPLATE = "decisions/<slug>.md"
MEMORY_FEATURE_PATH_TEMPLATE = "features/<slug>.md"
MEMORY_DOMAIN_PATH_TEMPLATE = "domains/<domain>.md"

SKILL_MANIFEST_FILE = "SKILL.md"
SKILL_CREATOR_DIR = f"{SANDBOX_ROOT}/skill-creator"
SKILL_CREATOR_ASSETS = "sandbox/skill-creator"
SKILL_CREATOR_DRAFTS_DIR = f"{SKILL_CREATOR_DIR}/drafts"
SKILL_CREATOR_IMPORTS_DIR = f"{SKILL_CREATOR_DIR}/imports"
SKILL_CREATOR_GUIDES_DIR = f"{SKILL_CREATOR_DIR}/guides"
SKILL_CREATOR_REFERENCES_DIR = f"{SKILL_CREATOR_DIR}/references"
SKILL_CREATOR_INDEX_FILE = "INDEX.md"
SKILL_CREATOR_INDEX_PATH = f"{SKILL_CREATOR_DIR}/{SKILL_CREATOR_INDEX_FILE}"
SKILL_CREATOR_CORE_GUIDE = f"{SKILL_CREATOR_GUIDES_DIR}/core.md"


def draft_root(session_id: str) -> str:
    return f"{SKILL_CREATOR_DRAFTS_DIR}/{session_id}"


def import_root(session_id: str) -> str:
    return f"{SKILL_CREATOR_IMPORTS_DIR}/{session_id}"
