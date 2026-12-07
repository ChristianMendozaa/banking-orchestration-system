"""Nodes for `turn_graph`, the port of `OrchestratorService.analyze_turn`.

Every node here is a faithful, line-by-line port of the original method
(`app/services/orchestrator.py`, pre-graph version) -- no behavior was changed, only the
control flow was made declarative. `PrioritizationAgent.run` stays a direct call inside
`persist_requirement` rather than its own node: it is a pure, synchronous, non-branching
scoring function, so promoting it to a node would only add indirection.
"""

from langgraph.graph import END
from langgraph.runtime import Runtime
from langgraph.types import Command

from app.core.errors import AppError
from app.core.metrics import (
    CLARIFICATION_OUTCOMES,
    STAGE_DURATION,
    UNRESOLVED_HANDOFFS,
)
from app.db.models import KioskSession, Requirement
from app.domain.enums import (
    Category,
    ClarificationOutcome,
    ConfirmationKind,
    ConsultationLevel,
    IntentStatus,
    SessionStatus,
)
from app.domain.schemas import ClassificationDecision
from app.services.agents.rules.language import (
    clarification_is_materially_simpler,
    comprehension_repair_question,
    unresolved_customer_summary,
)
from app.services.agents.rules.sensitivity import _LEVEL_ORDER, sensitivity_floor
from app.services.graph import confirmation_nodes
from app.services.graph.conversation_context import as_classification_input, build_dialogue
from app.services.graph.state import (
    CLARIFICATION_JOINER,
    CLOSING_SOURCE,
    GraphContext,
    OrchestrationState,
)


def requires_confirmation(decision: ClassificationDecision) -> bool:
    """Confirmation is friction that only earns its keep when something happens after it
    that can't be undone -- identification, or a human handoff. GENERAL is exactly the
    consultation level that never needs identification (`create_case_for_requirement`
    below always makes it ANONIMO) and the only level `InitialAttentionAgent` will ground
    at all -- so a confident GENERAL classification resolves on this same turn instead of
    asking "Me confirmas si...?" for a question the kiosk is about to just answer or
    forward on its own. (The `force_human` fallback never reaches this predicate -- it is
    a low-confidence guess routed straight to its own always-confirms node below.)

    GENERAL alone is not enough to bet that on, though. Skipping confirmation now also
    skips identification and the human handoff in the same HTTP request, and the eval run
    of 2026-08-18 has the classifier returning GENERAL at 0.99 confidence for "me robaron
    mi tarjeta de debito" -- while its own `security_incident` / `distress_detected` flags
    and a REPORTE_FRAUDE category said the opposite. When the classifier contradicts
    itself, take the safe reading and confirm: two independent signals have to agree before
    a session resolves itself in one turn."""
    if decision.consultation_level != ConsultationLevel.GENERAL:
        return True
    if decision.security_incident or decision.distress_detected:
        return True
    # A fraud report is about this person's own money by definition; an informational
    # question about fraud comes back as CONSULTA_GENERAL, not REPORTE_FRAUDE.
    return decision.category is Category.REPORTE_FRAUDE


async def guard_turn(state: OrchestrationState, runtime: Runtime[GraphContext]) -> Command:
    """Idempotency and state-machine guards, ported verbatim from `analyze_turn`
    (lines 72-105 of the pre-graph orchestrator). Ordering matters: a stale-retry
    short-circuit is checked before the `TURN_ALREADY_COMPLETED` error, which is
    checked before the state/clarification-flag guards."""
    db = runtime.context.db
    repository = runtime.context.repository
    kiosk_session = state["kiosk_session"]
    payload = state["turn_payload"]

    existing = await repository.requirement_by_turn(db, kiosk_session.id, payload.turn_id)
    if kiosk_session.status == SessionStatus.AWAITING_CONFIRMATION or (
        kiosk_session.status == SessionStatus.NEEDS_CLARIFICATION and existing
    ):
        pending = await repository.latest_requirement(db, kiosk_session.id)
        if pending:
            return Command(goto=END, update={"requirement": pending})
    if existing:
        # A GENERAL request now resolves -- and moves the session to RESOLVED_AUTOMATIC /
        # ASSIGNED -- on its very first turn (see accept/auto_capture below), so a retried
        # request with the same turn_id no longer lands while the session is still
        # AWAITING_CONFIRMATION the way the branch above handles. Replay it the same way:
        # hand back the already-built result instead of raising TURN_ALREADY_COMPLETED for
        # a request the client may simply be retrying after a dropped response. This is
        # replay of the *same* turn_id only; a genuinely new question after an automatic
        # answer is a follow-up and is handled below.
        if existing.classification_source == CLOSING_SOURCE:
            return Command(
                goto=END, update={"requirement": existing, "next_action": "CLOSE_CONVERSATION"}
            )
        if existing.confirmation_decision is True and kiosk_session.status in {
            SessionStatus.RESOLVED_AUTOMATIC,
            SessionStatus.ASSIGNED,
        }:
            return Command(
                goto=END, update={"requirement": existing, "next_action": "BUILD_RESULT"}
            )
        raise AppError(
            "TURN_ALREADY_COMPLETED",
            "Ese turno ya fue procesado y el flujo avanzó",
            409,
            {"status": kiosk_session.status.value},
        )

    resumed_after_answer = kiosk_session.status == SessionStatus.RESOLVED_AUTOMATIC
    if resumed_after_answer:
        # A follow-up question after an automatic answer. `cases.session_id` is no longer
        # unique, so this opens a second case instead of 409-ing the
        # customer out of the conversation -- someone who asks two things ("el horario, y
        # además un cargo que no reconozco") gets both answered rather than whichever one
        # the classifier ranked first. ASSIGNED is deliberately not in here: a person is
        # already holding that case, and the kiosk must not open a parallel one behind
        # them. The counters are per-need, so the new question gets its own budget.
        await _ensure_turn_budget(runtime, kiosk_session)
        kiosk_session.status = SessionStatus.LISTENING
        kiosk_session.clarification_count = 0
        kiosk_session.correction_count = 0

    if (
        kiosk_session.status == SessionStatus.DECLINED
        and kiosk_session.decline_count < runtime.context.settings.kiosk_max_consecutive_declines
    ):
        # A decline the session can recover from. The kiosk named what it attends and kept
        # listening, so this is the person trying again -- or the customer speaking after a
        # bystander's sentence was the one declined. Same budget as a follow-up: the turn
        # limit is what stops decline -> clarify -> decline from running forever, because
        # each of those resets the counters below.
        await _ensure_turn_budget(runtime, kiosk_session)
        kiosk_session.status = SessionStatus.LISTENING
        kiosk_session.clarification_count = 0
        kiosk_session.correction_count = 0

    allowed_statuses = {
        SessionStatus.CREATED,
        SessionStatus.LISTENING,
        SessionStatus.NEEDS_CLARIFICATION,
    }
    if kiosk_session.status not in allowed_statuses:
        raise AppError(
            "INVALID_SESSION_STATE",
            "La sesión no admite un nuevo turno en su estado actual",
            409,
            {"status": kiosk_session.status.value},
        )
    if payload.is_clarification != (kiosk_session.status == SessionStatus.NEEDS_CLARIFICATION):
        raise AppError(
            "INVALID_CLARIFICATION",
            "El indicador de aclaracion no coincide con el estado de la sesion",
            409,
        )

    return Command(goto="mask_pii", update={"resumed_after_answer": resumed_after_answer})


async def _ensure_turn_budget(runtime: Runtime[GraphContext], kiosk_session: KioskSession) -> None:
    turns = await runtime.context.repository.turn_count(runtime.context.db, kiosk_session.id)
    if turns >= runtime.context.settings.kiosk_max_turns:
        raise AppError(
            "SESSION_TURN_LIMIT_REACHED",
            (
                "Esta atención alcanzó el límite de consultas. "
                "Inicia una nueva sesión si necesitas continuar."
            ),
            409,
            {"max_turns": runtime.context.settings.kiosk_max_turns},
        )


async def mask_pii(state: OrchestrationState, runtime: Runtime[GraphContext]) -> dict:
    """Mask the turn, and give the classifier the conversation it is part of.

    Until 2026-09-05 the dialogue envelope was built only for a clarification -- a turn the
    kiosk itself had asked for. Every voluntary follow-up ("¿y los sábados?", "¿y si trabajo
    por mi cuenta?") arrived as an isolated fragment, was classified as one, and was embedded
    as one. It is built for every turn now, from the session's own stored conversation, and
    the classifier resolves the reference into `standalone_question` -- which costs no extra
    round trip, because that call was already happening.
    """
    kiosk_session = state["kiosk_session"]
    payload = state["turn_payload"]
    db = runtime.context.db
    masked = runtime.context.pii.mask(payload.transcript)
    context = masked.masked_text
    previous_routing_category = None
    previous_clarification_question = None
    clarification: dict | None = None
    active_topic = None
    active_category = None

    previous = await runtime.context.repository.latest_requirement(db, kiosk_session.id)
    if previous:
        active_topic = previous.customer_summary
        active_category = previous.routing_category.value

    if payload.is_clarification and previous:
        previous_routing_category = previous.routing_category
        previous_clarification_question = previous.clarification_question
        context = f"{previous.masked_text}{CLARIFICATION_JOINER}{masked.masked_text}"
        clarification = {
            "original_unresolved_need": previous.masked_text.split(CLARIFICATION_JOINER, 1)[0],
            "previous_kiosk_question": previous.clarification_question,
            "previous_customer_summary": previous.customer_summary,
            "accumulated_masked_context": previous.masked_text,
            "is_clarification": True,
            "clarification_count": kiosk_session.clarification_count,
            "routing_category": previous.routing_category.value,
            "security_incident": previous.security_incident,
            "urgency_detected": previous.urgency_detected,
        }
        previous.active = False

    dialogue = await build_dialogue(
        db,
        kiosk_session.id,
        latest_customer_reply=masked.masked_text,
        active_topic=active_topic,
        active_category=active_category,
        clarification=clarification,
    )
    correction: dict = {}
    if (
        not payload.is_clarification
        and kiosk_session.status == SessionStatus.LISTENING
        and kiosk_session.correction_count > 0
    ):
        rejected = await runtime.context.repository.rejected_requirement(db, kiosk_session.id)
        if rejected is not None:
            correction = {
                "corrected_masked_text": rejected.masked_text,
                "corrected_category": rejected.routing_category,
            }
    return {
        **correction,
        "masked_context": context,
        # Only a clarification has an accumulated context to tell apart from the reply.
        "latest_masked_reply": masked.masked_text if clarification is not None else None,
        "classification_input": as_classification_input(dialogue),
        "previous_routing_category": previous_routing_category,
        "previous_clarification_question": previous_clarification_question,
        "pii_metadata": {"types": masked.pii_types, "counts": masked.counts},
    }


async def classify(state: OrchestrationState, runtime: Runtime[GraphContext]) -> dict:
    with STAGE_DURATION.labels(stage="classify").time():
        decision, source = await runtime.context.classifier.run_with_source(
            state["masked_context"],
            state["classification_input"],
            latest_reply=state.get("latest_masked_reply"),
        )
    if (
        decision.clarification_outcome
        in {ClarificationOutcome.DID_NOT_UNDERSTAND, ClarificationOutcome.NO_USEFUL_DETAIL}
        and state.get("previous_routing_category") is not None
    ):
        decision = decision.model_copy(update={"category": state["previous_routing_category"]})
    if decision.clarification_outcome is ClarificationOutcome.DID_NOT_UNDERSTAND:
        decision = decision.model_copy(
            update={
                "clarification_question": comprehension_repair_question(
                    decision.category,
                    decision.clarification_question,
                    state.get("previous_clarification_question"),
                )
            }
        )
    decision, source = _keep_floor_through_correction(state, decision, source)
    if state["turn_payload"].is_clarification:
        CLARIFICATION_OUTCOMES.labels(outcome=decision.clarification_outcome.value).inc()
    # Carried separately from `decision` because it is a retrieval key, not a decision: the
    # backend still owns category, level, state and whether the turn resolves at all. The
    # keyword fallback classifier leaves it empty, and retrieval falls back to the summary.
    standalone = (decision.standalone_question or "").strip()
    return {
        "decision": decision,
        "classification_source": source,
        "standalone_question": standalone,
    }


def _keep_floor_through_correction(
    state: OrchestrationState, decision: ClassificationDecision, source: str
) -> tuple[ClassificationDecision, str]:
    """A correction that stays on the same topic keeps what the person said about their own
    products before it.

    Rejecting a read-back says the kiosk misunderstood what the person wants, not that "yo
    tengo mi cuenta aquí" stopped being true. The corrected turn used to be classified on
    its own words alone, so a credit request that opened as SENSIBLE came back GENERAL and
    anonymous once the person restated it (2026-12-07). A correction to another topic ("no,
    solo quería el horario") carries nothing over: the earlier words were about something
    the person no longer asks for.
    """
    corrected_text = state.get("corrected_masked_text")
    if not corrected_text or state.get("corrected_category") is not decision.category:
        return decision, source
    floor = sensitivity_floor(corrected_text, decision.category)
    if floor is None or _LEVEL_ORDER[floor] <= _LEVEL_ORDER[decision.consultation_level]:
        return decision, source
    return decision.model_copy(update={"consultation_level": floor}), "MODEL+FLOOR"


def route_ambiguity(state: OrchestrationState, runtime: Runtime[GraphContext]) -> str:
    decision = state["decision"]
    kiosk_session = state["kiosk_session"]
    settings = runtime.context.settings
    # The floors beat the model here too: `sensitivity_floor` has already run, so a
    # "gracias, y además me robaron la tarjeta" that the model misread as a goodbye still
    # carries the raised level or the incident flag, and is never closed over.
    if (
        decision.closing_turn
        and not decision.additional_needs
        and state.get("resumed_after_answer", False)
        and decision.consultation_level is ConsultationLevel.GENERAL
        and not decision.security_incident
        and not decision.distress_detected
    ):
        return "close_conversation"
    if decision.out_of_scope:
        return "decline"
    if decision.clarification_outcome is ClarificationOutcome.DID_NOT_UNDERSTAND:
        if kiosk_session.clarification_count >= settings.max_clarifications:
            return "force_human"
        return (
            "clarify"
            if clarification_is_materially_simpler(
                decision.clarification_question,
                state.get("previous_clarification_question"),
            )
            else "force_human"
        )
    needs_clarification = (
        decision.ambiguous or decision.confidence < settings.classification_confidence_threshold
    )
    if needs_clarification and kiosk_session.clarification_count < settings.max_clarifications:
        return "clarify"
    if needs_clarification:
        return "force_human"
    return "accept"


async def clarify(state: OrchestrationState) -> dict:
    kiosk_session = state["kiosk_session"]
    kiosk_session.clarification_count += 1
    kiosk_session.status = SessionStatus.NEEDS_CLARIFICATION
    return {}


async def force_human(state: OrchestrationState) -> dict:
    """The clarification budget ran out and the kiosk still cannot pin the request down.

    The level drops to GENERAL on purpose: `create_case_for_requirement` reads it to decide
    ANONIMO vs PENDIENTE, and demanding an identity card for a request nobody understood is
    exactly the over-identification the policy forbids. The category is retained only as a
    routing hint for `PrioritizationAgent` and `DerivationAgent`; `intent_status` and the
    neutral handoff summary prevent it from becoming a claimed customer action. Flattening it to
    CONSULTA_GENERAL was handing the executive a card or fraud matter labelled as a
    low-priority general query, which is what the 2026-08-18 judges flagged on
    `ambiguo_persistente` and `cliente_no_entiende_la_pregunta`. A guess about the topic is
    still worth more to the person at the counter than no guess at all, and unlike
    identification it costs nothing if it is wrong: the executive sees the transcript.
    """
    UNRESOLVED_HANDOFFS.inc()
    handoff_summary = unresolved_customer_summary(state["decision"].category)
    decision = state["decision"].model_copy(
        update={
            "summary": handoff_summary,
            "customer_summary": handoff_summary,
            "consultation_level": ConsultationLevel.GENERAL,
            "ambiguous": True,
            "clarification_question": None,
            # Candidate secondary needs are not independently confirmed when the intake is
            # unresolved. Preserve the whole dialogue in masked_text and create one neutral
            # assistance case instead of materializing guesses as extra tickets.
            "additional_needs": [],
        }
    )
    # An unresolved anonymous handoff performs no banking action and requests no identity.
    # Finalize it directly instead of asking permission and later overriding a rejection to
    # that same offer. Intent confirmations remain unchanged for understood sensitive needs.
    return {
        "decision": decision,
        "force_human": True,
        "intent_status": IntentStatus.UNRESOLVED,
        "confirmation_kind": ConfirmationKind.HUMAN_HANDOFF,
        "handoff_summary": handoff_summary,
        "auto_resolve": True,
    }


async def accept(state: OrchestrationState) -> dict:
    kiosk_session = state["kiosk_session"]
    if requires_confirmation(state["decision"]):
        kiosk_session.status = SessionStatus.AWAITING_CONFIRMATION
        return {"auto_resolve": False}
    # GENERAL and confident: skip the confirmation round-trip entirely. The session status
    # is set later, inside the shared finalize subgraph (automatic resolution / route_human),
    # exactly as it would be for a confirmed requirement -- see auto_capture below.
    return {"auto_resolve": True}


async def close_conversation(state: OrchestrationState) -> dict:
    """The person is done: "ya está, gracias, eso era todo" after an automatic answer.

    Until 2026-10-21 that sentence went down the follow-up path as a new question, failed
    grounding (there is nothing in it to ground) and came back as a ticket for an executive
    -- the `horarios_ambiguo` eval was handed "Voy a derivarte con un ejecutivo" right after
    it said thank you. The session returns to the state it was in, nothing is opened, and
    the requirement row is kept only for turn_id idempotency and the audit trail.
    """
    kiosk_session = state["kiosk_session"]
    kiosk_session.status = SessionStatus.RESOLVED_AUTOMATIC
    decision = state["decision"].model_copy(
        update={
            "summary": "La persona da por terminada la atención.",
            "category": Category.CONSULTA_GENERAL,
            "consultation_level": ConsultationLevel.GENERAL,
            "ambiguous": False,
            "clarification_question": None,
            "additional_needs": [],
        }
    )
    return {
        "decision": decision,
        "classification_source": CLOSING_SOURCE,
        "next_action": "CLOSE_CONVERSATION",
    }


async def decline(state: OrchestrationState) -> dict:
    """The kiosk is an unauthenticated public surface with a fixed set of banking
    services -- it has no privileged mode to unlock and no way to serve a request outside
    that set. `route_ambiguity` sends anything the classifier marks `out_of_scope` here
    before it ever reaches a confirmation step, so an out-of-domain or privileged-access
    request is never echoed back as if it were serviceable. No case or ticket is ever
    created for a declined turn.

    A decline no longer ends the session by itself: `decline_count` counts them in a row,
    and `guard_turn` takes a new turn from DECLINED until it reaches
    `kiosk_max_consecutive_declines`."""
    kiosk_session = state["kiosk_session"]
    kiosk_session.decline_count += 1
    decision = state["decision"].model_copy(
        update={
            "summary": state["masked_context"][:500],
            "category": Category.CONSULTA_GENERAL,
            "consultation_level": ConsultationLevel.GENERAL,
            "ambiguous": False,
            "clarification_question": None,
            "confidence": max(state["decision"].confidence, 0.5),
        }
    )
    kiosk_session.status = SessionStatus.DECLINED
    return {"decision": decision}


async def persist_requirement(state: OrchestrationState, runtime: Runtime[GraphContext]) -> dict:
    kiosk_session = state["kiosk_session"]
    payload = state["turn_payload"]
    decision = state["decision"]
    # Every node that reaches here except `decline` leaves the session out of DECLINED, so
    # this is where a turn the kiosk could work with breaks a run of declines.
    if kiosk_session.status != SessionStatus.DECLINED:
        kiosk_session.decline_count = 0
    proposed_priority = runtime.context.prioritizer.run(
        decision.category,
        decision.summary,
        kiosk_session.preferential_attention,
        urgency_detected=decision.urgency_detected,
        security_incident=decision.security_incident,
        distress_detected=decision.distress_detected,
    )
    requirement = Requirement(
        session_id=kiosk_session.id,
        turn_id=payload.turn_id,
        need_index=0,
        masked_text=state["masked_context"],
        pii_metadata=state["pii_metadata"],
        summary=decision.summary,
        customer_summary=decision.customer_summary,
        category=decision.category,
        routing_category=decision.category,
        proposed_priority=proposed_priority,
        consultation_level=decision.consultation_level,
        confidence=decision.confidence,
        classification_source=state["classification_source"],
        ambiguous=decision.ambiguous,
        clarification_outcome=decision.clarification_outcome,
        intent_status=state.get("intent_status", IntentStatus.CONFIRMED),
        confirmation_kind=state.get("confirmation_kind", ConfirmationKind.INTENT),
        handoff_summary=state.get("handoff_summary"),
        clarification_question=decision.clarification_question,
        force_human=state.get("force_human", False),
        urgency_detected=decision.urgency_detected,
        security_incident=decision.security_incident,
        distress_detected=decision.distress_detected,
        # A closing turn is not a topic: leaving it active would make "gracias" the
        # `active_topic` the next turn's classification is read against.
        active=state["classification_source"] != CLOSING_SOURCE,
    )
    runtime.context.db.add(requirement)
    for index, need in enumerate(decision.additional_needs, start=1):
        priority = runtime.context.prioritizer.run(
            need.category,
            need.summary,
            kiosk_session.preferential_attention,
            urgency_detected=need.urgency_detected,
            security_incident=need.security_incident,
            distress_detected=need.distress_detected,
        )
        runtime.context.db.add(
            Requirement(
                session_id=kiosk_session.id,
                turn_id=payload.turn_id,
                need_index=index,
                masked_text=state["masked_context"],
                pii_metadata=state["pii_metadata"],
                summary=need.summary,
                customer_summary=need.customer_summary,
                category=need.category,
                routing_category=need.category,
                proposed_priority=priority,
                consultation_level=need.consultation_level,
                confidence=need.confidence,
                classification_source=state["classification_source"],
                ambiguous=False,
                clarification_outcome=decision.clarification_outcome,
                intent_status=state.get("intent_status", IntentStatus.CONFIRMED),
                confirmation_kind=state.get("confirmation_kind", ConfirmationKind.INTENT),
                active=False,
                urgency_detected=need.urgency_detected,
                security_incident=need.security_incident,
                distress_detected=need.distress_detected,
            )
        )
    await runtime.context.db.flush()
    return {"requirement": requirement}


def route_after_persist(state: OrchestrationState) -> str:
    return "auto_capture" if state.get("auto_resolve") else "end"


async def auto_capture(state: OrchestrationState, runtime: Runtime[GraphContext]) -> dict:
    """Only reached from `accept` when `requires_confirmation` said no: the requirement is
    treated as implicitly confirmed -- same as the confirmation_graph's explicit
    `confirmed=true` path -- so a customer who somehow revisits it later hits the ordinary
    replay-healing logic in `confirmation_nodes.heal_decision` / `handle_replay` instead of
    a state this graph never expected."""
    requirement = state["requirement"]
    requirement.confirmation_decision = True
    case = await confirmation_nodes.create_case_for_requirement(
        runtime.context.db, state["kiosk_session"], requirement
    )
    return {"case": case}
