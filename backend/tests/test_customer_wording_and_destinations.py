"""What the kiosk tells the person, and how many destinations it gives them.

Each test pins one wording or routing rule that a correct outcome still got wrong for the
person standing at the kiosk: a renewal announced as a block, a daughter's request about her
late mother reduced to "una consulta bancaria", no acknowledgement of distress, two tickets
for what one specialist handles, and no word about preferential attention.
"""

from uuid import uuid4

import pytest

from app.db.models import KioskSession, Requirement
from app.domain.enums import (
    Category,
    ClarificationOutcome,
    ConfirmationKind,
    ConsultationLevel,
    IntentStatus,
    Priority,
    SessionStatus,
)
from app.domain.schemas import ClassificationDecision, ClassifiedNeed, ExecutiveAssignment
from app.services.agents import ClassificationAgent, customer_summary_is_natural
from app.services.intake import IntakePlanner
from app.services.orchestrator.responses import analysis_response
from app.services.orchestrator.speech import (
    EMPATHY_TEXT,
    HANDOFF_REASONS,
    PREFERENTIAL_HANDOFF_NOTE,
    handoff_plan,
)

pytestmark = [pytest.mark.unit, pytest.mark.regression]


def _assignment() -> ExecutiveAssignment:
    return ExecutiveAssignment(
        id=uuid4(), name="Ana Rojas", title="Tarjetas", window_number="Ventanilla 3"
    )


# --- handoff wording -----------------------------------------------------------------------


def test_card_handoff_reason_does_not_assume_a_block() -> None:
    """BLOQUEO_TARJETA also covers renewing, replacing and re-enabling a card."""
    reason = HANDOFF_REASONS[Category.BLOQUEO_TARJETA]
    assert "bloquear" not in reason.lower()
    assert "tarjeta" in reason


def test_handoff_mentions_preferential_attention_below_urgent_cases() -> None:
    speech, plan = handoff_plan(
        category=Category.CONSULTA_GENERAL,
        ticket_number=7,
        estimated_wait_minutes=8,
        assignment=_assignment(),
        urgent_case=False,
        preferential=True,
    )
    assert PREFERENTIAL_HANDOFF_NOTE.strip() in speech
    assert plan.facts["preferencial"] == "sí"

    urgent_speech, urgent_plan = handoff_plan(
        category=Category.REPORTE_FRAUDE,
        ticket_number=8,
        estimated_wait_minutes=8,
        assignment=_assignment(),
        urgent_case=True,
        preferential=True,
    )
    assert PREFERENTIAL_HANDOFF_NOTE.strip() not in urgent_speech
    assert "preferencial" not in urgent_plan.facts


def test_handoff_without_preferential_attention_says_nothing_about_it() -> None:
    speech, plan = handoff_plan(
        category=Category.CONSULTA_GENERAL,
        ticket_number=9,
        estimated_wait_minutes=8,
        assignment=_assignment(),
        urgent_case=False,
    )
    assert "preferencial" not in speech
    assert "preferencial" not in plan.facts


# --- customer summaries --------------------------------------------------------------------


@pytest.mark.parametrize(
    "summary",
    (
        "Quieres saber si quedó saldo en la cuenta de tu papá y cómo cerrar su cuenta.",
        "Quieres saber cómo se puede cobrar la renta de tu abuela con su poder notarial.",
        "Necesitas saber qué documentos necesita el banco para la cuenta de tu hijo.",
        "Quieres que tu empleador deposite tu sueldo y sabes que su contador pide una constancia.",
    ),
)
def test_summaries_about_a_third_person_are_natural(summary: str) -> None:
    assert customer_summary_is_natural(summary)


@pytest.mark.parametrize(
    "summary",
    (
        "Necesitas bloquear su tarjeta.",
        "El usuario necesita denunciar un fraude.",
        "Necesitas que usted confirme el monto.",
        "Quieres que la persona reciba su extracto.",
    ),
)
def test_formal_or_third_person_address_is_still_rejected(summary: str) -> None:
    assert not customer_summary_is_natural(summary)


async def test_classifier_keeps_a_summary_about_a_relative(settings) -> None:
    summary = "Quieres saber si quedó dinero en la cuenta de tu mamá y cómo se puede cerrar."

    class Provider:
        async def classify(self, _: str) -> ClassificationDecision:
            return ClassificationDecision(
                summary="Necesita cerrar la cuenta de su madre fallecida",
                customer_summary=summary,
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.PERSONALIZADA,
                confidence=0.9,
                ambiguous=False,
            )

    result = await ClassificationAgent(settings, Provider()).run("mi mamá falleció")
    assert result.customer_summary == summary


# --- empathy -------------------------------------------------------------------------------


def _session(*, clarifications: int = 0, corrections: int = 0, clarify: bool = False):
    return KioskSession(
        id=uuid4(),
        status=(
            SessionStatus.NEEDS_CLARIFICATION if clarify else SessionStatus.AWAITING_CONFIRMATION
        ),
        clarification_count=clarifications,
        correction_count=corrections,
        decline_count=0,
    )


def _requirement(*, distressed: bool, question: str | None = None) -> Requirement:
    return Requirement(
        id=uuid4(),
        session_id=uuid4(),
        turn_id=uuid4(),
        masked_text="texto",
        pii_metadata={},
        summary="Necesita cerrar una cuenta",
        customer_summary="Quieres cerrar la cuenta de tu mamá.",
        category=Category.CONSULTA_GENERAL,
        routing_category=Category.CONSULTA_GENERAL,
        proposed_priority=Priority.MEDIO,
        consultation_level=ConsultationLevel.PERSONALIZADA,
        confidence=0.9,
        clarification_outcome=ClarificationOutcome.NOT_APPLICABLE,
        intent_status=IntentStatus.CONFIRMED,
        confirmation_kind=ConfirmationKind.INTENT,
        clarification_question=question,
        distress_detected=distressed,
    )


def test_first_confirmation_to_a_distressed_person_acknowledges_it(settings) -> None:
    response = analysis_response(_session(), _requirement(distressed=True), settings)
    assert response.speech_text.startswith(EMPATHY_TEXT)
    assert response.speech_plan.facts["empatia"] == EMPATHY_TEXT
    assert response.speech_plan.fallback_text == response.speech_text


def test_first_clarification_to_a_distressed_person_acknowledges_it(settings) -> None:
    response = analysis_response(
        _session(clarifications=1, clarify=True),
        _requirement(distressed=True, question="¿Quieres saber si quedó dinero?"),
        settings,
    )
    assert response.speech_text.startswith(EMPATHY_TEXT)


def test_empathy_is_said_once_and_only_on_distress(settings) -> None:
    later = analysis_response(_session(clarifications=1), _requirement(distressed=True), settings)
    calm = analysis_response(_session(), _requirement(distressed=False), settings)
    assert EMPATHY_TEXT not in later.speech_text
    assert EMPATHY_TEXT not in calm.speech_text


# --- one destination per specialist ----------------------------------------------------------


def _need(summary: str, level: ConsultationLevel, category=Category.CONSULTA_GENERAL):
    return ClassifiedNeed(
        summary=summary,
        customer_summary=f"Quieres {summary.lower()}.",
        category=category,
        consultation_level=level,
        confidence=0.9,
    )


def _decision(primary: ClassifiedNeed, *others: ClassifiedNeed) -> ClassificationDecision:
    return ClassificationDecision(
        summary=primary.summary,
        customer_summary="Quieres resolver las dos cosas.",
        category=primary.category,
        consultation_level=primary.consultation_level,
        confidence=primary.confidence,
        ambiguous=False,
        additional_needs=list(others),
    )


def test_two_personal_needs_for_the_same_specialist_share_one_case() -> None:
    planned = IntakePlanner().plan(
        _decision(
            _need("Cobrar una pensión en esta agencia", ConsultationLevel.PERSONALIZADA),
            _need("Saber si ya llegó el depósito de la pensión", ConsultationLevel.PERSONALIZADA),
        )
    )
    assert planned.additional_needs == []
    assert "Cobrar una pensión" in planned.summary
    assert "depósito de la pensión" in planned.summary
    assert planned.customer_summary == "Quieres resolver las dos cosas."


def test_the_merged_case_keeps_the_highest_level_and_every_signal() -> None:
    sensitive = _need(
        "Reponer una tarjeta dañada", ConsultationLevel.SENSIBLE, Category.BANCA_DIGITAL
    ).model_copy(update={"distress_detected": True})
    planned = IntakePlanner().plan(
        _decision(
            _need(
                "Cambiar el correo de la app", ConsultationLevel.PERSONALIZADA, sensitive.category
            ),
            sensitive,
        )
    )
    assert planned.additional_needs == []
    assert planned.consultation_level is ConsultationLevel.SENSIBLE
    assert planned.distress_detected is True


def test_a_general_question_stays_its_own_need() -> None:
    """A GENERAL need may be answered from the corpus; folding it into a ticket would send a
    person to a queue for something the kiosk can answer."""
    planned = IntakePlanner().plan(
        _decision(
            _need(
                "Iniciar un crédito hoy",
                ConsultationLevel.PERSONALIZADA,
                Category.SOLICITUD_CREDITO,
            ),
            _need(
                "Requisitos de un crédito", ConsultationLevel.GENERAL, Category.SOLICITUD_CREDITO
            ),
        )
    )
    assert [need.consultation_level for need in planned.additional_needs] == [
        ConsultationLevel.GENERAL
    ]


def test_needs_for_different_specialists_stay_apart() -> None:
    planned = IntakePlanner().plan(
        _decision(
            _need("Abrir una caja de ahorro", ConsultationLevel.PERSONALIZADA),
            _need(
                "Habilitar la banca móvil", ConsultationLevel.PERSONALIZADA, Category.BANCA_DIGITAL
            ),
        )
    )
    assert len(planned.additional_needs) == 1
