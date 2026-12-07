"""Shared state and runtime-context shapes for the kiosk orchestration graphs.

Architecture note: these graphs are compiled WITHOUT a checkpointer (see `builder.py`).
Each customer turn is already a separate HTTP request, so the request boundary is the
"pause" -- a LangGraph checkpointer + `interrupt()` would duplicate state `SessionStatus`
already owns, and would create a second source of truth that commits in a different
transaction than the SQLAlchemy row it must stay consistent with. See the architecture
plan (Decision 1) for the full reasoning.

Because there is no checkpointer, state is never serialized, so `OrchestrationState`
carries live SQLAlchemy ORM row objects directly (the same objects the pre-graph
`OrchestratorService` methods already passed to each other as plain arguments) rather
than IDs the nodes would have to re-fetch. If a checkpointer is ever introduced, this
state shape must be redesigned around IDs first -- do not add one without revisiting
this file.

`GraphContext` is the one and only place a live `AsyncSession` may live. It is injected
via LangGraph's `Runtime[GraphContext]`, never placed in state.
"""

from dataclasses import dataclass
from typing import TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import CaseRecord, KioskSession, Requirement, Ticket
from app.db.repositories import CaseRepository
from app.domain.enums import Category, ConfirmationKind, IdentificationStatus, IntentStatus
from app.domain.schemas import (
    ClassificationDecision,
    ConfirmationReading,
    ConfirmationRequest,
    GroundingAttempt,
    IdentificationRequest,
    TurnRequest,
)
from app.services.agents import (
    ClassificationAgent,
    DerivationAgent,
    InitialAttentionAgent,
    PrioritizationAgent,
)
from app.services.pii import PIIMaskingService


@dataclass(slots=True)
class GraphContext:
    db: AsyncSession
    settings: Settings
    repository: CaseRepository
    pii: PIIMaskingService
    classifier: ClassificationAgent
    prioritizer: PrioritizationAgent
    derivation: DerivationAgent
    initial_attention: InitialAttentionAgent


# How `turn_nodes.mask_pii` joins a clarification onto the requirement it clarifies.
# `finalize_nodes.attempt_grounding` splits on it to retry retrieval with the clarification
# alone, so the two must agree on the exact string.
CLARIFICATION_JOINER = "\nAclaracion: "

# `Requirement.classification_source` of a turn that only closed the conversation. It is how
# a retried closing turn is recognised without a column of its own: the row exists for
# turn_id idempotency and the audit trail, and no case is ever opened for it.
CLOSING_SOURCE = "CLOSING"


class OrchestrationState(TypedDict, total=False):
    # Always present at graph entry.
    kiosk_session: KioskSession

    # Entry payloads, one per graph.
    turn_payload: TurnRequest
    confirmation_payload: ConfirmationRequest
    identification_payload: IdentificationRequest

    # turn_graph working state.
    masked_context: str
    # The clarification reply on its own, without the opener it is appended to in
    # `masked_context`. None outside a clarification turn.
    latest_masked_reply: str | None
    classification_input: str
    previous_routing_category: Category
    # The request whose read-back the person rejected, when this turn is their correction.
    # What they said about their own products there still holds if the correction stays on
    # the same topic. Absent on every other turn.
    corrected_masked_text: str
    corrected_category: Category
    previous_clarification_question: str
    pii_metadata: dict
    decision: ClassificationDecision
    classification_source: str
    # The turn with its references to the conversation resolved, from the classification
    # call. Retrieval embeds it instead of the fragment the person actually said, which is
    # what makes "¿y los sábados?" find branch hours. Absent when finalize is reached from
    # the confirmation or identification graph, where retrieval falls back to the summary.
    standalone_question: str
    force_human: bool
    intent_status: IntentStatus
    confirmation_kind: ConfirmationKind
    handoff_summary: str
    auto_resolve: bool
    # Set by `guard_turn` when this turn reopened a session the kiosk had already answered.
    # Only then can a turn close the conversation: a "gracias" with nothing answered before
    # it is not a goodbye the kiosk can take at face value.
    resumed_after_answer: bool

    # confirmation_graph working state: what the reply to the confirmation question meant.
    # Set by `interpret_confirmation`, read by `apply_confirmation` and by the adapter,
    # which needs the correction the person gave so they are not asked to repeat it.
    confirmation_reading: ConfirmationReading

    # Shared across graphs once known.
    requirement: Requirement
    case: CaseRecord | None

    # Set by every confirmation_graph / identification_graph terminal node; tells the
    # OrchestratorService adapter which existing response-shaping helper to call after
    # ainvoke() returns (_capture_result / _identification_result / _build_result). The
    # graphs only perform state transitions; response shaping stays plain Python, exactly
    # as it was pre-graph -- see builder.py module docstring.
    next_action: str

    # identification_graph working state.
    identifier_hash: str
    client_reference_id: UUID | None
    identification_result_status: IdentificationStatus

    # finalize subgraph working state.
    grounding_attempt: GroundingAttempt
    grounding_attempted: bool
    ticket: Ticket
