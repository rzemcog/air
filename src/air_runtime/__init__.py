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
from .enrichment import (
    ApplicationAuthority,
    EnrichedMetadata,
    EnrichmentRecord,
    SourceSpan,
    TrustTier,
    VerificationStatus,
    enrich_skill_deterministic,
)
from .indexer import ModuleCandidate, SearchCandidate, SearchResult, SkillIndex, SyncReport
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
from .parser import SkillParseError, extract_markdown_sections, parse_skill_dir
from .registry import (
    PinnedSkillError,
    SecurityGateError,
    SkillNotFoundError,
    SkillsRegistry,
)
from .selection_gate import SelectionDecision, SelectionGate
from .session import RecoveryPlan, SessionIdentityError, SessionState, SessionStateStore, TraceLogger
from .trust import TrustAssessment, TrustPolicyEngine, TrustProfileKind

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "AIRCore",
    "AIRMcpServer",
    "AgentProfile",
    "ApplicationAuthority",
    "BlockedResolutionError",
    "DirSyncSummary",
    "EmbedResult",
    "EmbeddingUnavailableError",
    "EnrichedMetadata",
    "EnrichmentRecord",
    "LifecycleEvent",
    "LoadResult",
    "LoadedSkill",
    "ModuleCandidate",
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
    "SessionIdentityError",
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
    "SourceSpan",
    "StaleResolutionError",
    "SyncReport",
    "TraceEvent",
    "TraceLogger",
    "TraceStage",
    "TrustAssessment",
    "TrustPolicyEngine",
    "TrustProfileKind",
    "TrustTier",
    "VerificationStatus",
    "cosine_similarity",
    "enrich_skill_deterministic",
    "extract_markdown_sections",
    "normalize_vector",
    "pack_vector",
    "parse_skill_dir",
    "unpack_vector",
]
