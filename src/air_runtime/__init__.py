"""AIR Core runtime models, parser, and SQLite-backed Skills Registry."""

from .core import AIRCore, BlockedResolutionError, DirSyncSummary, RuntimeTurnResult, StaleResolutionError
from .embeddings import (
    EmbedResult,
    EmbeddingUnavailableError,
    OllamaEmbedClient,
    cosine_similarity,
    normalize_vector,
    pack_vector,
    unpack_vector,
)
from .indexer import SearchCandidate, SearchResult, SkillIndex, SyncReport
from .loader import LoadResult, LoadedSkill, SelectiveLoader
from .mcp_server import AIRMcpServer
from .models import (
    AgentProfile,
    LifecycleEvent,
    PolicyModality,
    PolicyRule,
    PolicySourceType,
    Scope,
    SecurityScanResult,
    SelectionOutcome,
    SkillModule,
    SkillOverlay,
    SkillPackage,
    SkillState,
    TraceEvent,
    TraceStage,
)
from .parser import SkillParseError, parse_skill_dir
from .registry import (
    PinnedSkillError,
    SecurityGateError,
    SkillNotFoundError,
    SkillsRegistry,
)
from .selection_gate import SelectionDecision, SelectionGate
from .session import RecoveryPlan, SessionState, SessionStateStore, TraceLogger

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "AIRCore",
    "AIRMcpServer",
    "AgentProfile",
    "BlockedResolutionError",
    "DirSyncSummary",
    "EmbedResult",
    "EmbeddingUnavailableError",
    "LifecycleEvent",
    "LoadResult",
    "LoadedSkill",
    "OllamaEmbedClient",
    "PinnedSkillError",
    "PolicyModality",
    "PolicyRule",
    "PolicySourceType",
    "RecoveryPlan",
    "RuntimeTurnResult",
    "Scope",
    "SearchCandidate",
    "SearchResult",
    "SecurityGateError",
    "SecurityScanResult",
    "SelectionDecision",
    "SelectionGate",
    "SelectionOutcome",
    "SelectiveLoader",
    "SessionState",
    "SessionStateStore",
    "SkillIndex",
    "SkillModule",
    "SkillNotFoundError",
    "SkillOverlay",
    "SkillPackage",
    "SkillParseError",
    "SkillState",
    "SkillsRegistry",
    "StaleResolutionError",
    "SyncReport",
    "TraceEvent",
    "TraceLogger",
    "TraceStage",
    "cosine_similarity",
    "normalize_vector",
    "pack_vector",
    "parse_skill_dir",
    "unpack_vector",
]
