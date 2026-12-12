"""4-axis trust profiles and activation policy engine for AIR Runtime."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

_VALID_MUTATION_AUTHORITIES = frozenset({"owner_local", "proposal_only", "read_only"})
_VALID_SECURITY_STATUSES = frozenset({"passed", "unscanned", "failed", "overridden"})
_VALID_FUNCTIONAL_VALIDITIES = frozenset({"verified", "unverified", "failed"})


class TrustProfileKind(str, Enum):
    """Trust profile governing auto-activation eligibility for a skill source."""

    TRUSTED_LOCAL = "trusted_local"
    STAGING_EXTERNAL = "staging_external"
    HERMES_PROPOSALS = "hermes_proposals"


@dataclass(frozen=True)
class TrustAssessment:
    """Four-axis orthogonal trust assessment for a skill version."""

    provenance_verified: bool
    mutation_authority: str  # "owner_local" | "proposal_only" | "read_only"
    security_status: str     # "passed" | "unscanned" | "failed" | "overridden"
    functional_validity: str # "verified" | "unverified" | "failed"

    def __post_init__(self) -> None:
        if not isinstance(self.provenance_verified, bool):
            raise ValueError(
                f"provenance_verified must be a bool, got {type(self.provenance_verified).__name__}"
            )
        if self.mutation_authority not in _VALID_MUTATION_AUTHORITIES:
            raise ValueError(
                f"Invalid mutation_authority {self.mutation_authority!r}; "
                f"expected one of {sorted(_VALID_MUTATION_AUTHORITIES)}"
            )
        if self.security_status not in _VALID_SECURITY_STATUSES:
            raise ValueError(
                f"Invalid security_status {self.security_status!r}; "
                f"expected one of {sorted(_VALID_SECURITY_STATUSES)}"
            )
        if self.functional_validity not in _VALID_FUNCTIONAL_VALIDITIES:
            raise ValueError(
                f"Invalid functional_validity {self.functional_validity!r}; "
                f"expected one of {sorted(_VALID_FUNCTIONAL_VALIDITIES)}"
            )


class TrustPolicyEngine:
    """Evaluates 4-axis trust assessments against trust profile policies.

    Trust is never determined solely by folder path.
    """

    @staticmethod
    def can_auto_activate(
        profile: TrustProfileKind | str,
        assessment: TrustAssessment,
        is_new_skill: bool,
    ) -> tuple[bool, str]:
        """Return (allowed, reason) for whether a skill version may auto-activate."""
        prof = profile if isinstance(profile, TrustProfileKind) else TrustProfileKind(str(profile))

        if prof in (TrustProfileKind.STAGING_EXTERNAL, TrustProfileKind.HERMES_PROPOSALS):
            return (False, f"{prof.value}:auto_activation_forbidden_always_staged")

        # TrustProfileKind.TRUSTED_LOCAL
        if assessment.security_status == "failed":
            return (False, "trusted_local:security_status_failed")
        if assessment.mutation_authority != "owner_local":
            return (
                False,
                f"trusted_local:mutation_authority_{assessment.mutation_authority}_not_owner_local",
            )
        if is_new_skill:
            return (False, "trusted_local:new_skill_requires_explicit_promotion")
        return (True, "trusted_local:owner_local_existing_skill_allowed")
