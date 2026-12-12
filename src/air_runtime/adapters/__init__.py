"""Dual-Harness Adapters for AIR Runtime (Codex Desktop/Windows + Antigravity)."""

from .antigravity import AntigravityAdapter
from .base import (
    BaseHostAdapter,
    DeliveryReceipt,
    HarnessKind,
    HostCapabilityContract,
    IsolationCheckResult,
    NativeAuthorityConflictError,
    NativeAuthorityGuard,
    NativeGuardResult,
    PreparedDelivery,
)
from .codex_desktop import CodexDesktopAdapter

__all__ = [
    "AntigravityAdapter",
    "BaseHostAdapter",
    "CodexDesktopAdapter",
    "DeliveryReceipt",
    "HarnessKind",
    "HostCapabilityContract",
    "IsolationCheckResult",
    "NativeAuthorityConflictError",
    "NativeAuthorityGuard",
    "NativeGuardResult",
    "PreparedDelivery",
]
