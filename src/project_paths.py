from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SRC_DIR.parent
BUSINESS_DATA_DIR = PROJECT_ROOT / "data" / "business"
DB_PATH = BUSINESS_DATA_DIR / "lending_v2.db"
DEFAULT_AS_OF = "2027-01-15"

PLATFORM_DATA_DIR = PROJECT_ROOT / "data" / "platform"
CATALOG_DIR = PLATFORM_DATA_DIR / "catalog"
CATALOG_REVISIONS_DIR = CATALOG_DIR / "revisions"
LEGACY_V2_PLATFORM_DIR = PLATFORM_DATA_DIR / "legacy_v2"
SECURITY_BASELINE_PATH = CATALOG_DIR / "security_baseline.json"
MODEL_CONFIG_PATH = PLATFORM_DATA_DIR / "model_provider.json"
MODEL_CONFIG_EXAMPLE_PATH = PLATFORM_DATA_DIR / "model_provider.example.json"
DOTENV_PATH = PROJECT_ROOT / ".env"

EVAL_DIR = PROJECT_ROOT / "eval"
EVAL_RUNS_DIR = EVAL_DIR / "runs"
LOGS_DIR = PROJECT_ROOT / "logs"
LLM_LOGS_DIR = LOGS_DIR / "llm_calls"
WEB_DIR = SRC_DIR / "web"
DOCS_DIR = PROJECT_ROOT / "docs"
