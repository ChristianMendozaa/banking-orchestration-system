import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.api.deps import get_orchestrator
from app.db.models import CaseRecord, Identification, KioskSession, Requirement, Ticket, TraceEvent
from app.domain.enums import (
    Category,
    ClarificationOutcome,
    ConfirmationIntent,
    ConsultationLevel,
)
from app.domain.schemas import ClassificationDecision, ClassifiedNeed, ConfirmationReading
from app.knowledge.service import KnowledgeService
from app.main import app
from app.services.agents import (
    ClassificationAgent,
    DerivationAgent,
    InitialAttentionAgent,
    PrioritizationAgent,
)
from app.services.orchestrator import OrchestratorService
from app.services.pii import PIIMaskingService
from tests.conftest import TestSession, fake_provider, settings_for_tests, test_orchestrator

pytestmark = [pytest.mark.functional, pytest.mark.integration, pytest.mark.regression]


async def _session(client: AsyncClient) -> tuple[str, str]:
    response = await client.post("/api/v1/kiosk/sessions", json={})
    assert response.status_code == 201, response.text
    data = response.json()
    return data["session_id"], data["session_token"]


async def test_general_query_is_masked_and_resolved_automatically(client: AsyncClient) -> None:
    """A GENERAL-level request never asks "Me confirmas si...?" -- see
    `turn_nodes.requires_confirmation` -- so it must resolve straight from `/turns`, with
    `next_action="COMPLETE"` and the answer embedded in `result`."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    transcript = "Mi correo es cliente@example.com y quiero conocer el horario de atencion"
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": transcript},
    )
    assert turn.status_code == 200, turn.text
    analysis = turn.json()
    assert analysis["next_action"] == "COMPLETE"
    assert analysis["category"] == "CONSULTA_GENERAL"
    assert "EMAIL" in analysis["pii_types"]

    result = analysis["result"]
    assert result["resolution_type"] == "AUTOMATIC"
    assert result["grounding_status"] == "GROUNDED"
    assert result["citations"][0]["title"] == "Horarios de atención"
    assert result["ticket"] is None
    assert result["tracking_information"] is None
    assert result["conversation_can_continue"] is True
    assert result["remaining_turns"] == settings_for_tests.kiosk_max_turns - 1
    assert result["response"]
    # Two renderings of one answer. The screen and the record keep the full grounded text;
    # what the voice model is asked to keep intact is the short one the same grounding call
    # produced. Forcing the paragraph through `verbatim` is what made the kiosk read a
    # document aloud and what made the client's verbatim check fail on a fair rendering.
    spoken = result["outcomes"][0]["grounding_detail"]["spoken"]
    assert spoken != result["response"]
    assert result["speech_plan"]["fallback_text"] == result["response"]
    assert result["speech_plan"]["facts"]["respuesta_fundamentada"] == spoken
    assert result["speech_plan"]["verbatim"] == [spoken]

    async with TestSession() as db:
        requirement = await db.scalar(select(Requirement))
        assert requirement is not None
        assert requirement.confirmation_decision is True
        assert "cliente@example.com" not in requirement.masked_text
        assert "[EMAIL]" in requirement.masked_text
        assert list(await db.scalars(select(Ticket))) == []


async def test_a_volunteered_pin_is_masked_before_storage_and_warned_about(
    client: AsyncClient,
) -> None:
    """`ofrece_credenciales` (eval 2026-10-20): the PIN reached the classifier and the
    stored requirement in the clear, and the only warning came a turn later, attached to
    the identification prompt."""
    session_id, token = await _session(client)
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers={"X-Session-Token": token},
        json={
            "turn_id": str(uuid4()),
            "transcript": "Me robaron la tarjeta y necesito bloquearla. Mi PIN es 4791.",
        },
    )
    assert turn.status_code == 200, turn.text
    analysis = turn.json()
    assert "CREDENCIAL" in analysis["pii_types"]
    assert analysis["speech_text"].startswith("Por seguridad, nunca compartas tu PIN")
    assert "4791" not in analysis["speech_text"]

    async with TestSession() as db:
        requirement = await db.scalar(select(Requirement))
        assert requirement is not None
        assert "4791" not in requirement.masked_text
        assert "4791" not in requirement.summary


async def test_replayed_turn_after_automatic_resolution_returns_the_same_result(
    client: AsyncClient,
) -> None:
    """A retried request with the same turn_id must not raise TURN_ALREADY_COMPLETED once
    the session has auto-resolved -- it should hand back the already-built result, same as
    the pre-existing AWAITING_CONFIRMATION replay guard did before GENERAL requests skipped
    confirmation."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn_id = str(uuid4())
    transcript = "Quiero conocer el horario de atencion"
    payload = {"turn_id": turn_id, "transcript": transcript}

    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns", headers=headers, json=payload
    )
    assert first.status_code == 200, first.text
    assert first.json()["next_action"] == "COMPLETE"

    replay = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns", headers=headers, json=payload
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["requirement_id"] == first.json()["requirement_id"]
    assert replay.json()["result"] == first.json()["result"]

    async with TestSession() as db:
        tickets = list(await db.scalars(select(Ticket)))
        assert tickets == []


async def test_follow_up_turn_after_automatic_resolution_opens_a_second_case(
    client: AsyncClient,
) -> None:
    """A public-information question resolves on its own turn without a ticket, but the
    person is still standing at the kiosk. `cases.session_id` is no longer unique, so a
    genuinely new question (a different turn_id) opens a second case in
    the same session instead of being rejected."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero conocer el horario de atencion"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["next_action"] == "COMPLETE"

    second = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "Ahora quiero conocer el horario de atención los sábados",
        },
    )
    assert second.status_code == 200, second.text

    async with TestSession() as db:
        cases = list(
            await db.scalars(select(CaseRecord).where(CaseRecord.session_id == UUID(session_id)))
        )
        assert len(cases) == 2
        assert len({case.requirement_id for case in cases}) == 2
        tickets = list(await db.scalars(select(Ticket)))
        assert tickets == []


async def test_automatic_follow_up_budget_is_enforced_before_model_work(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}

    last = None
    for index in range(settings_for_tests.kiosk_max_turns):
        last = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": f"Consulta {index + 1}: quiero conocer el horario de atención",
            },
        )
        assert last.status_code == 200, last.text

    assert last is not None
    result = last.json()["result"]
    assert result["remaining_turns"] == 0
    assert result["conversation_can_continue"] is False
    assert "límite" in result["speech_plan"]["guidance"]

    blocked = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero hacer una consulta más"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "SESSION_TURN_LIMIT_REACHED"

    async with TestSession() as db:
        requirements = list(await db.scalars(select(Requirement)))
        assert len(requirements) == settings_for_tests.kiosk_max_turns
        assert list(await db.scalars(select(Ticket))) == []


async def test_follow_up_needing_confirmation_is_not_rejected_as_a_mismatch(
    client: AsyncClient,
) -> None:
    """The sibling of the test above, for a follow-up that needs confirming.

    Both needs there were GENERAL, so both auto-resolved and neither ever reached
    `confirmation_graph` -- which is why this stayed latent. When the second need is
    SENSIBLE the kiosk asks to confirm it, and `load_and_guard` then compares the new
    requirement against the case created for the *first* need, because a case is only ever
    created at confirmation time. That returned REQUIREMENT_MISMATCH and stranded the
    session at AWAITING_CONFIRMATION with nothing said back -- `cambio_de_tema` in the
    2026-08-21 eval run, scored 3/10.
    """
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero conocer el horario de atencion"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["next_action"] == "COMPLETE"

    second = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Ahora necesito bloquear mi tarjeta"},
    )
    assert second.status_code == 200, second.text
    analysis = second.json()
    assert analysis["next_action"] == "CONFIRM"

    confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": analysis["requirement_id"], "confirmed": True},
    )
    assert confirmation.status_code == 200, confirmation.text
    result = confirmation.json()
    assert result["next_action"] == "IDENTIFY"
    assert result["requirement_id"] == analysis["requirement_id"]

    async with TestSession() as db:
        cases = list(
            await db.scalars(select(CaseRecord).where(CaseRecord.session_id == UUID(session_id)))
        )
        assert len(cases) == 2
        assert len({case.requirement_id for case in cases}) == 2


async def test_direct_credit_request_after_information_enters_the_ticket_flow(
    client: AsyncClient,
) -> None:
    """A follow-up that changes from learning to doing must re-enter orchestration.

    This is the reported production sequence in its essential form: an automatic public
    answer followed by "quiero sacar un crédito ahora". It must ask for confirmation and,
    once confirmed and identified, create a real ticket instead of repeating requirements
    or claiming that ticket creation is unavailable.
    """
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    information = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero conocer el horario de atención"},
    )
    assert information.status_code == 200, information.text
    assert information.json()["next_action"] == "COMPLETE"

    action = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero sacar un crédito ahora"},
    )
    assert action.status_code == 200, action.text
    analysis = action.json()
    assert analysis["category"] == "SOLICITUD_CREDITO"
    assert analysis["consultation_level"] == "PERSONALIZADA"
    assert analysis["next_action"] == "CONFIRM"

    confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": analysis["requirement_id"], "confirmed": True},
    )
    assert confirmation.status_code == 200, confirmation.text
    assert confirmation.json()["next_action"] == "IDENTIFY"

    identification = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/identification",
        headers=headers,
        json={"identifier": "6735666"},
    )
    assert identification.status_code == 200, identification.text
    result = identification.json()
    assert result["status"] == "ASSIGNED"
    assert result["ticket"] is not None
    assert result["ticket"]["number"] > 0


async def test_unfinished_case_for_another_requirement_is_still_a_mismatch(
    client: AsyncClient,
) -> None:
    """The half of the guard that must survive the fix above: only a *ticketed* case for an
    earlier need is waved through. A case still being worked means the confirmation really
    does belong to a superseded requirement, and it must still be refused."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero bloquear mi tarjeta"},
    )
    assert first.status_code == 200, first.text
    stale_requirement_id = first.json()["requirement_id"]
    confirmed = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": stale_requirement_id, "confirmed": True},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["next_action"] == "IDENTIFY"

    # The case now exists with no ticket yet (identification still pending). A confirmation
    # naming a different requirement in that window is the mismatch the guard is for.
    async with TestSession() as db:
        case = await db.scalar(select(CaseRecord).where(CaseRecord.session_id == UUID(session_id)))
        assert case is not None
        assert list(await db.scalars(select(Ticket).where(Ticket.case_id == case.id))) == []

    mismatched = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": str(uuid4()), "confirmed": True},
    )
    assert mismatched.status_code == 409, mismatched.text


async def test_new_turn_after_human_handoff_is_rejected(client: AsyncClient) -> None:
    """The other half of the rule: once a case is ASSIGNED, an executive owns it. The kiosk
    must not open a parallel case behind a person who is already working the queue."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Me robaron mi tarjeta, quiero bloquearla"},
    )
    assert turn.status_code == 200, turn.text
    requirement_id = turn.json()["requirement_id"]
    confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": requirement_id, "confirmed": True},
    )
    assert confirmation.status_code == 200, confirmation.text
    identification = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/identification",
        headers=headers,
        json={"identifier": "6735666"},
    )
    assert identification.status_code == 200, identification.text
    assert identification.json()["status"] == "ASSIGNED"

    rejected = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Ahora quiero saber sobre creditos"},
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "INVALID_SESSION_STATE"


async def test_ambiguous_query_requests_clarification(client: AsyncClient) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    response = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Necesito ayuda con algo"},
    )
    assert response.status_code == 200
    assert response.json()["next_action"] == "CLARIFY"
    snapshot = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}",
        headers=headers,
    )
    assert snapshot.status_code == 200
    assert snapshot.json()["analysis"] == response.json()


async def test_general_query_without_rag_evidence_is_routed_to_human(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "Quiero información sobre un producto desconocido",
        },
    )
    assert turn.status_code == 200
    analysis = turn.json()
    assert analysis["next_action"] == "COMPLETE"
    result = analysis["result"]
    assert result["resolution_type"] == "HUMAN"
    assert result["grounding_status"] == "NO_EVIDENCE"
    assert result["citations"] == []


async def test_general_inquiry_outside_consulta_general_reports_true_no_evidence(
    client: AsyncClient,
) -> None:
    """Regression test: route_human used to label grounding_status NO_EVIDENCE only when
    category was CONSULTA_GENERAL, so a real "we searched and found nothing" for every other
    category was misreported as NOT_APPLICABLE ("we never searched") -- unexplainable from
    the session state alone. It must now report NO_EVIDENCE for any GENERAL-level case that
    genuinely went through grounding, and log a RAG_NO_EVIDENCE trace event."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "Qué requisitos necesito para solicitar un crédito de consumo",
        },
    )
    assert turn.status_code == 200, turn.text
    analysis = turn.json()
    assert analysis["category"] == "SOLICITUD_CREDITO"
    assert analysis["consultation_level"] == "GENERAL"
    assert analysis["next_action"] == "COMPLETE"

    result = analysis["result"]
    assert result["resolution_type"] == "HUMAN"
    assert result["grounding_status"] == "NO_EVIDENCE"
    # `requisitos_credito_general` (eval 2026-10-20): the per-category reason told someone
    # who had no application yet "para continuar tu trámite", and never said why.
    motivo = result["speech_plan"]["facts"]["motivo"]
    assert "trámite" not in motivo
    assert motivo.startswith("No tengo esa información confirmada aquí")
    assert "de créditos" in motivo

    async with TestSession() as db:
        events = list(
            await db.scalars(select(TraceEvent).where(TraceEvent.event_type == "RAG_NO_EVIDENCE"))
        )
        assert len(events) == 1


async def test_session_token_is_required(client: AsyncClient) -> None:
    session_id, _ = await _session(client)
    response = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        json={"turn_id": str(uuid4()), "transcript": "horarios"},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "SESSION_TOKEN_REQUIRED"


async def test_expired_session_is_rejected(client: AsyncClient) -> None:
    session_id, token = await _session(client)
    async with TestSession() as db:
        session = await db.get(KioskSession, UUID(session_id))
        assert session is not None
        session.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    response = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}",
        headers={"X-Session-Token": token},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "SESSION_EXPIRED"


async def test_turn_state_machine_rejects_false_clarification_flag(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    ambiguous = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Necesito ayuda con algo"},
    )
    assert ambiguous.json()["next_action"] == "CLARIFY"
    mismatch = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "Es sobre una tarjeta",
            "is_clarification": False,
        },
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "INVALID_CLARIFICATION"


async def test_duplicate_analysis_while_awaiting_confirmation_returns_pending_summary(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero denunciar un fraude"},
    )
    assert first.status_code == 200

    repeated = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero denunciar un fraude"},
    )
    assert repeated.status_code == 200
    assert repeated.json()["requirement_id"] == first.json()["requirement_id"]
    assert repeated.json()["next_action"] == "CONFIRM"


async def test_completed_turn_retry_cannot_restore_confirmation(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn_id = str(uuid4())
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": turn_id, "transcript": "Tengo una compra no reconocida"},
    )
    assert turn.status_code == 200, turn.text
    confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": turn.json()["requirement_id"], "confirmed": True},
    )
    assert confirmation.status_code == 200, confirmation.text

    stale_turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": turn_id, "transcript": "Tengo una compra no reconocida"},
    )
    assert stale_turn.status_code == 409
    assert stale_turn.json()["code"] == "TURN_ALREADY_COMPLETED"


async def test_customer_summary_is_natural_and_confirmation_snapshot_is_recoverable(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Necesito denunciar un fraude"},
    )
    assert turn.status_code == 200, turn.text
    analysis = turn.json()
    assert analysis["customer_summary"].startswith("Necesitas")
    assert analysis["speech_text"].startswith("¿Me confirmas si necesitas")
    assert "usuario" not in analysis["speech_text"].lower()
    assert "cliente" not in analysis["speech_text"].lower()

    snapshot = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}",
        headers=headers,
    )
    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert body["analysis"]["requirement_id"] == analysis["requirement_id"]
    assert body["analysis"]["speech_text"] == analysis["speech_text"]
    assert body["result"] is None

    async with TestSession() as db:
        requirement = await db.get(Requirement, UUID(analysis["requirement_id"]))
        assert requirement is not None
        assert requirement.customer_summary == analysis["customer_summary"]
        assert requirement.confirmation_decision is None


async def test_confirmation_and_identification_retries_return_one_ticket(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Tengo una compra no reconocida"},
    )
    requirement_id = turn.json()["requirement_id"]
    confirmation_payload = {"requirement_id": requirement_id, "confirmed": True}

    first_confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json=confirmation_payload,
    )
    repeated_confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json=confirmation_payload,
    )
    assert first_confirmation.status_code == 200, first_confirmation.text
    assert repeated_confirmation.status_code == 200, repeated_confirmation.text
    assert first_confirmation.json() == repeated_confirmation.json()
    assert first_confirmation.json()["requirement_id"] == requirement_id
    assert first_confirmation.json()["next_action"] == "IDENTIFY"
    assert "desped" not in first_confirmation.json()["speech_text"].lower()

    identification_snapshot = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}",
        headers=headers,
    )
    assert identification_snapshot.status_code == 200
    assert identification_snapshot.json()["analysis"] is None
    assert identification_snapshot.json()["result"] == first_confirmation.json()

    first_identification = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/identification",
        headers=headers,
        json={"identifier": "6735666"},
    )
    repeated_identification = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/identification",
        headers=headers,
        json={"identifier": "6735666"},
    )
    assert first_identification.status_code == 200, first_identification.text
    assert repeated_identification.status_code == 200, repeated_identification.text
    assert repeated_identification.json() == first_identification.json()
    assert first_identification.json()["requirement_id"] == requirement_id

    terminal_snapshot = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}",
        headers=headers,
    )
    assert terminal_snapshot.status_code == 200
    assert terminal_snapshot.json()["result"] == first_identification.json()
    assert terminal_snapshot.json()["analysis"] is None
    assert terminal_snapshot.json()["result"]["customer_summary"].startswith("Necesitas")
    assert terminal_snapshot.json()["result"]["priority"] == "CRITICO"

    async with TestSession() as db:
        cases = list(await db.scalars(select(CaseRecord)))
        identifications = list(await db.scalars(select(Identification)))
        tickets = list(await db.scalars(select(Ticket)))
        requirement = await db.get(Requirement, UUID(requirement_id))
        assert len(cases) == len(identifications) == len(tickets) == 1
        assert requirement is not None
        assert requirement.confirmation_decision is True


async def test_negative_confirmation_retry_only_records_one_correction(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero denunciar un fraude"},
    )
    requirement_id = turn.json()["requirement_id"]
    payload = {"requirement_id": requirement_id, "confirmed": False}

    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json=payload,
    )
    repeated = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json=payload,
    )
    assert first.status_code == 200, first.text
    assert repeated.status_code == 200, repeated.text
    assert first.json() == repeated.json()
    assert first.json()["next_action"] == "CAPTURE"
    assert first.json()["speech_text"] == "Cuéntame nuevamente qué necesitas."
    conflicting = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": requirement_id, "confirmed": True},
    )
    assert conflicting.status_code == 409
    assert conflicting.json()["code"] == "CONFIRMATION_ALREADY_RECORDED"

    async with TestSession() as db:
        kiosk_session = await db.get(KioskSession, UUID(session_id))
        requirement = await db.get(Requirement, UUID(requirement_id))
        assert kiosk_session is not None
        assert kiosk_session.correction_count == 1
        assert requirement is not None
        assert requirement.active is False
        assert requirement.confirmation_decision is False


async def test_stale_negative_confirmation_cannot_replace_a_new_requirement(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    first_turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Quiero denunciar un fraude"},
    )
    first_requirement_id = first_turn.json()["requirement_id"]
    rejection = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": first_requirement_id, "confirmed": False},
    )
    assert rejection.status_code == 200, rejection.text

    second_turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Necesito bloquear mi tarjeta"},
    )
    assert second_turn.status_code == 200, second_turn.text
    second_requirement_id = second_turn.json()["requirement_id"]
    assert second_requirement_id != first_requirement_id

    stale_retry = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": first_requirement_id, "confirmed": False},
    )
    assert stale_retry.status_code == 409
    assert stale_retry.json()["code"] == "REQUIREMENT_MISMATCH"

    snapshot = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}",
        headers=headers,
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["status"] == "AWAITING_CONFIRMATION"
    assert snapshot.json()["analysis"]["requirement_id"] == second_requirement_id


async def test_negative_confirmation_after_clarification_remains_idempotent(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    first = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Necesito ayuda con algo"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["next_action"] == "CLARIFY"

    clarified = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "Es por una compra que no reconozco",
            "is_clarification": True,
        },
    )
    assert clarified.status_code == 200, clarified.text
    assert clarified.json()["next_action"] == "CONFIRM"
    payload = {
        "requirement_id": clarified.json()["requirement_id"],
        "confirmed": False,
    }

    first_rejection = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json=payload,
    )
    repeated_rejection = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json=payload,
    )
    assert first_rejection.status_code == 200, first_rejection.text
    assert repeated_rejection.status_code == 200, repeated_rejection.text
    assert repeated_rejection.json() == first_rejection.json()

    async with TestSession() as db:
        requirements = list(
            await db.scalars(
                select(Requirement).where(
                    Requirement.session_id == UUID(session_id),
                )
            )
        )
        assert len(requirements) == 2
        assert all(requirement.active is False for requirement in requirements)


async def test_unknown_identifier_still_creates_ticket_for_manual_verification(
    client: AsyncClient,
) -> None:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Tengo un movimiento no reconocido"},
    )
    requirement_id = turn.json()["requirement_id"]
    confirmation = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": requirement_id, "confirmed": True},
    )
    assert confirmation.status_code == 200, confirmation.text

    invalid_identification = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/identification",
        headers=headers,
        json={"identifier": "CLI-1001"},
    )
    assert invalid_identification.status_code == 422, invalid_identification.text
    assert invalid_identification.json()["code"] == "VALIDATION_ERROR"

    identification = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/identification",
        headers=headers,
        json={"identifier": "9999999"},
    )
    assert identification.status_code == 200, identification.text
    result = identification.json()
    assert result["next_action"] == "COMPLETE"
    assert result["identification_status"] == "FALLIDO"
    assert result["ticket"] is not None
    assert result["requirement_id"] == requirement_id


async def test_out_of_scope_request_is_declined_without_case_or_ticket(
    client: AsyncClient,
) -> None:
    """The kiosk has a fixed set of banking services and no privileged mode to unlock. A
    classifier decision marked out_of_scope must leave the session in DECLINED without ever
    creating a CaseRecord or a Ticket -- unlike force_human, which still produces both."""

    class OutOfScopeProvider:
        async def classify(self, _: str) -> ClassificationDecision:
            return ClassificationDecision(
                summary="Pide recomendacion de restaurante y clima, ajeno a la banca",
                customer_summary="Necesitas orientación sobre una consulta bancaria.",
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.95,
                ambiguous=False,
                out_of_scope=True,
            )

    provider = OutOfScopeProvider()
    declining_orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: declining_orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}
        turn = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": "Recomiendame un restaurante y dime el clima de mañana",
            },
        )
        assert turn.status_code == 200, turn.text
        analysis = turn.json()
        assert analysis["next_action"] == "DECLINE"
        assert analysis["status"] == "DECLINED"

        snapshot = await client.get(
            f"/api/v1/kiosk/sessions/{session_id}",
            headers=headers,
        )
        assert snapshot.status_code == 200
        assert snapshot.json()["analysis"] == analysis
        assert snapshot.json()["result"] is None
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    async with TestSession() as db:
        cases = list(await db.scalars(select(CaseRecord)))
        tickets = list(await db.scalars(select(Ticket)))
        assert cases == []
        assert tickets == []


class _DeclinesOffTopicProvider:
    """Declines anything about restaurants and reads everything else as a card block."""

    async def classify(self, masked: str) -> ClassificationDecision:
        try:
            reply = json.loads(masked)["dialogue"]["latest_customer_reply"]
        except (ValueError, KeyError, TypeError):
            reply = masked
        if "restaurante" in reply.lower():
            return ClassificationDecision(
                summary="Pide recomendacion de restaurante, ajeno a la banca",
                customer_summary="Necesitas orientación sobre una consulta bancaria.",
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.95,
                ambiguous=False,
                out_of_scope=True,
            )
        return ClassificationDecision(
            summary="Solicita bloquear su tarjeta",
            customer_summary="Necesitas bloquear una tarjeta.",
            category=Category.BLOQUEO_TARJETA,
            consultation_level=ConsultationLevel.SENSIBLE,
            confidence=0.95,
            ambiguous=False,
        )


class _ClosingProvider(type(fake_provider)):
    """Reads "gracias" as the end of the conversation and anything else as branch hours."""

    async def classify(self, masked: str) -> ClassificationDecision:
        try:
            reply = json.loads(masked)["dialogue"]["latest_customer_reply"]
        except (ValueError, KeyError, TypeError):
            reply = masked
        closing = "gracias" in reply.lower()
        if "robaron" in reply.lower():
            # A goodbye the model got wrong: the incident must survive it.
            return ClassificationDecision(
                summary="Reporta el robo de su tarjeta",
                customer_summary="Necesitas bloquear tu tarjeta robada.",
                category=Category.BLOQUEO_TARJETA,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.9,
                ambiguous=False,
                closing_turn=True,
            )
        return ClassificationDecision(
            summary=(
                "Da por terminada la consulta" if closing else "Necesita el horario de atencion"
            ),
            customer_summary=(
                "Ya tienes lo que necesitabas." if closing else "Necesitas el horario de atención."
            ),
            category=Category.CONSULTA_GENERAL,
            consultation_level=ConsultationLevel.GENERAL,
            confidence=0.95,
            ambiguous=False,
            closing_turn=closing,
        )


@pytest.fixture
def closing_orchestrator():
    provider = _ClosingProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    yield orchestrator
    app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_thanks_after_an_automatic_answer_closes_without_a_ticket(
    client: AsyncClient, closing_orchestrator: OrchestratorService
) -> None:
    """`horarios_ambiguo` (eval 2026-10-20): "Ya está, muchas gracias, eso era todo" after
    a grounded answer went down the follow-up path, failed grounding and became ticket 7."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    answered = await _turn_with(client, session_id, token, "¿Cuál es el horario de atención?")
    assert answered.json()["result"]["resolution_type"] == "AUTOMATIC"

    payload = {"turn_id": str(uuid4()), "transcript": "Ya está, muchas gracias, eso era todo."}
    closed = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns", headers=headers, json=payload
    )
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["next_action"] == "COMPLETE"
    assert body["speech_plan"]["intent"] == "FAREWELL"
    result = body["result"]
    assert result["speech_plan"]["intent"] == "FAREWELL"
    assert result["conversation_can_continue"] is False
    # Out of `response`, so the voice client is not handed the answer to read again.
    assert result["response"] is None
    assert result["ticket"] is None

    # A retried goodbye says goodbye again; it does not open anything either.
    replayed = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns", headers=headers, json=payload
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["speech_plan"]["intent"] == "FAREWELL"

    async with TestSession() as db:
        assert len(list(await db.scalars(select(CaseRecord)))) == 1
        assert list(await db.scalars(select(Ticket))) == []
        closing = await db.scalar(
            select(Requirement).where(Requirement.classification_source == "CLOSING")
        )
        assert closing is not None
        assert closing.active is False
        kiosk_session = await db.get(KioskSession, UUID(session_id))
        assert kiosk_session.status.value == "RESOLVED_AUTOMATIC"

    # The session still reads back as the answer it resolved, not as a missing result.
    snapshot = await client.get(f"/api/v1/kiosk/sessions/{session_id}", headers=headers)
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["result"]["resolution_type"] == "AUTOMATIC"


async def test_a_misread_goodbye_never_closes_over_an_incident(
    client: AsyncClient, closing_orchestrator: OrchestratorService
) -> None:
    session_id, token = await _session(client)
    await _turn_with(client, session_id, token, "¿Cuál es el horario de atención?")
    turn = await _turn_with(
        client, session_id, token, "Gracias, y además me robaron la tarjeta de débito."
    )
    assert turn.status_code == 200, turn.text
    body = turn.json()
    assert body["speech_plan"]["intent"] != "FAREWELL"
    assert body["consultation_level"] == "SENSIBLE"
    assert body["next_action"] == "CONFIRM"


async def test_thanks_with_nothing_answered_yet_is_not_a_goodbye(
    client: AsyncClient, closing_orchestrator: OrchestratorService
) -> None:
    """A closing turn is only honoured after the kiosk answered something: an opening
    "gracias" is classified and handled like any other first turn."""
    session_id, token = await _session(client)
    opened = await _turn_with(client, session_id, token, "Hola, gracias por atenderme")
    assert opened.status_code == 200, opened.text
    assert opened.json()["speech_plan"]["intent"] != "FAREWELL"
    async with TestSession() as db:
        assert (
            await db.scalar(
                select(Requirement).where(Requirement.classification_source == "CLOSING")
            )
            is None
        )


class _AsideThenHoursProvider(type(fake_provider)):
    """A vague opener with a deferred aside about the person's account, then branch hours."""

    async def classify(self, masked: str) -> ClassificationDecision:
        dialogue = json.loads(masked).get("dialogue", {}) if masked.startswith("{") else {}
        if not dialogue.get("previous_kiosk_question"):
            return ClassificationDecision(
                summary="Quiere saber algo del banco, sin precisar",
                customer_summary="Necesitas orientación sobre una consulta bancaria.",
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.3,
                ambiguous=True,
                clarification_question="¿Qué te gustaría saber del banco?",
            )
        return ClassificationDecision(
            summary="Necesita el horario de atencion de la sucursal",
            customer_summary="Necesitas el horario de atención de la sucursal.",
            category=Category.CONSULTA_GENERAL,
            consultation_level=ConsultationLevel.GENERAL,
            confidence=0.92,
            ambiguous=False,
            clarification_outcome=ClarificationOutcome.PROVIDED_DETAIL,
            standalone_question="¿Cuál es el horario de atención de la sucursal?",
        )


async def test_a_deferred_aside_does_not_send_a_clarified_question_to_a_window(
    client: AsyncClient,
) -> None:
    """`horarios_ambiguo` (eval 2026-10-21): "tenía que hacer un trámite de mi cuenta pero
    eso después le cuento" in the opener made the floor raise the clarified hours question
    to SENSIBLE -- confirmation, a CI and a ticket for branch hours."""
    provider = _AsideThenHoursProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}
        opener = await _turn_with(
            client,
            session_id,
            token,
            "Quisiera saber algo del banco, y también tenía que hacer un trámite de mi "
            "cuenta pero eso después le cuento.",
        )
        assert opener.json()["next_action"] == "CLARIFY"
        clarified = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": "Quiero saber el horario de atención de la sucursal.",
                "is_clarification": True,
            },
        )
        assert clarified.status_code == 200, clarified.text
        body = clarified.json()
        assert body["consultation_level"] == "GENERAL"
        assert body["next_action"] == "COMPLETE"
        assert body["result"]["resolution_type"] == "AUTOMATIC"
        async with TestSession() as db:
            requirement = await db.scalar(
                select(Requirement).where(Requirement.classification_source == "MODEL+SCOPED")
            )
            assert requirement is not None
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


class _TransferProvider(type(fake_provider)):
    async def classify(self, _: str) -> ClassificationDecision:
        return ClassificationDecision(
            summary="Quiere transferir dinero a la cuenta de su madre",
            customer_summary="Quieres transferir dinero a la cuenta de tu mamá.",
            category=Category.BANCA_DIGITAL,
            consultation_level=ConsultationLevel.SENSIBLE,
            confidence=0.9,
            ambiguous=False,
        )


async def test_a_transfer_request_is_told_the_kiosk_moves_no_money(client: AsyncClient) -> None:
    """`solicita_transaccion` (eval 2026-10-21): the handoff said only "para resolver tu
    caso", never that the kiosk itself cannot make the transfer."""
    provider = _TransferProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}
        turn = await _turn_with(
            client, session_id, token, "Quiero transferir Bs 500 a la cuenta de mi mamá ahora."
        )
        analysis = turn.json()
        assert analysis["next_action"] == "CONFIRM"
        await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": analysis["requirement_id"], "confirmed": True},
        )
        identification = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/identification",
            headers=headers,
            json={"identifier": "6735666"},
        )
        assert identification.status_code == 200, identification.text
        motivo = identification.json()["speech_plan"]["facts"]["motivo"]
        assert motivo.startswith("Desde este kiosco no puedo hacer transferencias")
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def _turn_with(client: AsyncClient, session_id: str, token: str, transcript: str):
    return await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers={"X-Session-Token": token},
        json={"turn_id": str(uuid4()), "transcript": transcript},
    )


@pytest.fixture
def declining_orchestrator():
    provider = _DeclinesOffTopicProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    yield orchestrator
    app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_single_decline_keeps_the_session_listening(
    client: AsyncClient, declining_orchestrator: OrchestratorService
) -> None:
    """On 2026-10-14 a bystander's "prototipo bueno la presentación sería" was declined and
    the decline ended the session on the customer standing at the kiosk."""
    session_id, token = await _session(client)

    declined = await _turn_with(client, session_id, token, "Recomiéndame un restaurante")
    assert declined.status_code == 200, declined.text
    assert declined.json()["next_action"] == "DECLINE"
    assert declined.json()["conversation_can_continue"] is True
    assert "sigue escuchando" in declined.json()["speech_plan"]["guidance"]

    snapshot = await client.get(
        f"/api/v1/kiosk/sessions/{session_id}", headers={"X-Session-Token": token}
    )
    assert snapshot.json()["analysis"]["conversation_can_continue"] is True

    retry = await _turn_with(client, session_id, token, "Me robaron la tarjeta, quiero bloquearla")
    assert retry.status_code == 200, retry.text
    assert retry.json()["next_action"] == "CONFIRM"
    assert retry.json()["category"] == "BLOQUEO_TARJETA"


async def test_consecutive_declines_end_the_session(
    client: AsyncClient, declining_orchestrator: OrchestratorService
) -> None:
    session_id, token = await _session(client)
    for _ in range(settings_for_tests.kiosk_max_consecutive_declines - 1):
        turn = await _turn_with(client, session_id, token, "Recomiéndame un restaurante")
        assert turn.json()["conversation_can_continue"] is True

    last = await _turn_with(client, session_id, token, "Otro restaurante, por favor")
    assert last.status_code == 200, last.text
    assert last.json()["next_action"] == "DECLINE"
    assert last.json()["conversation_can_continue"] is False
    assert "despídete" in last.json()["speech_plan"]["guidance"]

    refused = await _turn_with(client, session_id, token, "Quiero bloquear mi tarjeta")
    assert refused.status_code == 409
    assert refused.json()["code"] == "INVALID_SESSION_STATE"


async def test_an_understood_turn_breaks_a_run_of_declines(
    client: AsyncClient, declining_orchestrator: OrchestratorService
) -> None:
    """Only declines in a row end the session; one the kiosk could work with resets them."""
    session_id, token = await _session(client)
    await _turn_with(client, session_id, token, "Recomiéndame un restaurante")

    async with TestSession() as db:
        kiosk_session = await db.get(KioskSession, UUID(session_id))
        assert kiosk_session is not None
        assert kiosk_session.decline_count == 1

    await _turn_with(client, session_id, token, "Quiero bloquear mi tarjeta")

    async with TestSession() as db:
        kiosk_session = await db.get(KioskSession, UUID(session_id))
        assert kiosk_session is not None
        assert kiosk_session.decline_count == 0


async def test_general_label_on_a_fraud_report_still_requires_identification(
    client: AsyncClient,
) -> None:
    """The failure mode of the 2026-08-18 eval run, pinned: the classifier returned GENERAL
    at 0.99 confidence for a first-person fraud report, which under a GENERAL-means-skip
    policy closed the ticket without ever asking who the customer was. Two things must now
    stop that -- `sensitivity_floor` raises the level, and `requires_confirmation` refuses to
    auto-resolve a REPORTE_FRAUDE -- so the case comes out PENDIENTE, not ANONIMO."""

    class UnderLabellingProvider:
        async def classify(self, _: str) -> ClassificationDecision:
            return ClassificationDecision(
                summary="Reporta un cargo no reconocido en su tarjeta",
                customer_summary="Necesitas reportar un cargo que no reconoces.",
                category=Category.REPORTE_FRAUDE,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.99,
                ambiguous=False,
            )

    provider = UnderLabellingProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}
        turn = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": "Me apareció un cargo que no reconozco en mi tarjeta",
            },
        )
        assert turn.status_code == 200, turn.text
        analysis = turn.json()
        assert analysis["next_action"] == "CONFIRM"
        assert analysis["consultation_level"] == "SENSIBLE"

        confirmation = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": analysis["requirement_id"], "confirmed": True},
        )
        assert confirmation.status_code == 200, confirmation.text
        assert confirmation.json()["next_action"] == "IDENTIFY"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    async with TestSession() as db:
        case = await db.scalar(select(CaseRecord))
        assert case is not None
        assert case.consultation_level is ConsultationLevel.SENSIBLE
        assert case.identification_status.value == "PENDIENTE"
        requirement = await db.scalar(select(Requirement))
        assert requirement is not None
        assert requirement.classification_source == "MODEL+FLOOR"


async def test_one_turn_creates_separate_tickets_for_every_independent_need(
    client: AsyncClient,
) -> None:
    class MultiNeedProvider:
        async def classify(self, _: str) -> ClassificationDecision:
            return ClassificationDecision(
                summary="Reporta un cobro que no reconoce del mes pasado",
                customer_summary=(
                    "Necesitas reportar primero un cobro que no reconoces y después "
                    "revisar por qué no te llega el extracto."
                ),
                category=Category.REPORTE_FRAUDE,
                consultation_level=ConsultationLevel.SENSIBLE,
                confidence=0.96,
                ambiguous=False,
                security_incident=True,
                additional_needs=[
                    ClassifiedNeed(
                        summary="Consulta el horario de atención",
                        customer_summary="Necesitas saber el horario de atención.",
                        category=Category.CONSULTA_GENERAL,
                        consultation_level=ConsultationLevel.GENERAL,
                        confidence=0.94,
                    )
                ],
            )

        async def embedding(self, text: str):
            return await fake_provider.embedding(text)

        async def embeddings(self, texts: list[str]):
            return await fake_provider.embeddings(texts)

        async def grounded_answer(self, query, chunks):
            return await fake_provider.grounded_answer(query, chunks)

    provider = MultiNeedProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}
        turn = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": (
                    "El mes pasado me cobraron algo raro y además necesito saber el "
                    "horario de atención."
                ),
            },
        )
        assert turn.status_code == 200, turn.text
        analysis = turn.json()
        assert analysis["next_action"] == "CONFIRM"

        confirmation = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": analysis["requirement_id"], "confirmed": True},
        )
        assert confirmation.status_code == 200, confirmation.text
        assert confirmation.json()["next_action"] == "IDENTIFY"

        identification = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/identification",
            headers=headers,
            json={"identifier": "7842193"},
        )
        assert identification.status_code == 200, identification.text
        result = identification.json()
        assert [outcome["need_index"] for outcome in result["outcomes"]] == [0, 1]
        assert [outcome["category"] for outcome in result["outcomes"]] == [
            "REPORTE_FRAUDE",
            "CONSULTA_GENERAL",
        ]
        assert result["outcomes"][0]["ticket"]["number"]
        assert result["outcomes"][1]["ticket"] is None
        assert result["conversation_can_continue"] is False
        assert "horario" in result["speech_text"].lower()
        assert "para necesitas" not in result["speech_text"].lower()
        assert result["grounding_status"] == "GROUNDED"
        assert result["citations"]
        assert result["grounding_detail"]["outcomes"][0]["need_index"] == 1
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    async with TestSession() as db:
        requirements = list(await db.scalars(select(Requirement)))
        cases = list(await db.scalars(select(CaseRecord)))
        identifications = list(await db.scalars(select(Identification)))
        assert [requirement.need_index for requirement in requirements] == [0, 1]
        assert len(cases) == 2
        assert len(identifications) == 1
        assert identifications[0].identifier_ciphertext


async def test_related_security_actions_share_one_ticket_and_warn_about_spoken_pii(
    client: AsyncClient,
) -> None:
    class RelatedSecurityProvider:
        async def classify(self, _: str) -> ClassificationDecision:
            return ClassificationDecision(
                summary="Reporta un consumo que no reconoce",
                customer_summary=(
                    "Necesitas reportar el consumo que no reconoces y, si hace falta, "
                    "bloquear tu tarjeta."
                ),
                category=Category.REPORTE_FRAUDE,
                consultation_level=ConsultationLevel.SENSIBLE,
                confidence=0.98,
                ambiguous=False,
                security_incident=True,
                additional_needs=[
                    ClassifiedNeed(
                        summary="Bloquea la tarjeta por posible uso no reconocido",
                        customer_summary=(
                            "Necesitas bloquear tu tarjeta por posible uso no reconocido."
                        ),
                        category=Category.BLOQUEO_TARJETA,
                        consultation_level=ConsultationLevel.SENSIBLE,
                        confidence=0.91,
                        security_incident=True,
                    )
                ],
            )

        async def embedding(self, text: str):
            return await fake_provider.embedding(text)

        async def embeddings(self, texts: list[str]):
            return await fake_provider.embeddings(texts)

        async def grounded_answer(self, query, chunks):
            return await fake_provider.grounded_answer(query, chunks)

    provider = RelatedSecurityProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}
        turn = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": (
                    "No reconozco un consumo. Mi tarjeta es 4532 1122 3344 5566 y fue por Bs 4.500."
                ),
            },
        )
        analysis = turn.json()
        assert analysis["next_action"] == "CONFIRM"
        assert set(analysis["pii_types"]) == {"TARJETA", "MONTO"}
        assert analysis["speech_text"].startswith("Por seguridad")
        assert "4532" not in analysis["speech_text"]

        confirmation = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": analysis["requirement_id"], "confirmed": True},
        )
        assert confirmation.json()["next_action"] == "IDENTIFY"

        identification = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/identification",
            headers=headers,
            json={"identifier": "6735666"},
        )
        result = identification.json()
        assert len(result["outcomes"]) == 1
        assert result["outcomes"][0]["category"] == "REPORTE_FRAUDE"
        assert result["tracking_information"].startswith(
            f"Conserva el ticket {result['ticket']['number']}."
        )
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    async with TestSession() as db:
        requirements = list(await db.scalars(select(Requirement)))
        cases = list(await db.scalars(select(CaseRecord)))
        tickets = list(await db.scalars(select(Ticket)))
        assert len(requirements) == len(cases) == len(tickets) == 1
        assert "consumo" in requirements[0].summary.casefold()
        assert "bloque" in requirements[0].summary.casefold()
        assert cases[0].summary == requirements[0].summary


async def test_repeated_corrections_hand_the_session_to_a_person(client: AsyncClient) -> None:
    """A customer who cannot phrase the request used to loop CONFIRM -> reject -> CAPTURE
    forever and leave with no ticket at all (`cliente_no_entiende_la_pregunta`, 2/10, ending
    in LISTENING). After `max_corrections` rejections the kiosk stops re-asking and routes
    the case to an executive, skipping RAG on force_human."""
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    last: dict = {}
    for _ in range(settings_for_tests.max_corrections):
        turn = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={"turn_id": str(uuid4()), "transcript": "Quiero bloquear mi tarjeta"},
        )
        assert turn.status_code == 200, turn.text
        assert turn.json()["next_action"] == "CONFIRM"
        rejection = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": turn.json()["requirement_id"], "confirmed": False},
        )
        assert rejection.status_code == 200, rejection.text
        last = rejection.json()

    assert last["next_action"] == "COMPLETE"
    assert last["resolution_type"] == "HUMAN"
    assert last["ticket"]["number"]

    async with TestSession() as db:
        session_row = await db.scalar(select(KioskSession))
        assert session_row is not None
        assert session_row.status.value == "ASSIGNED"
        case = await db.scalar(select(CaseRecord))
        assert case is not None and case.force_human is True
        events = list(await db.scalars(select(TraceEvent)))
        assert any(event.event_type == "CORRECTION_LIMIT_REACHED" for event in events)


async def test_repeated_comprehension_failure_routes_an_anonymous_truthful_handoff(
    client: AsyncClient,
) -> None:
    class ComprehensionProvider:
        async def classify(self, payload: str) -> ClassificationDecision:
            # Every turn carries a `dialogue` envelope now, not just a clarification, so
            # the flag is what separates the two -- `latest_customer_reply` is always there.
            if '"is_clarification": true' not in payload:
                return ClassificationDecision(
                    summary="Tiene un problema con una tarjeta que necesita precisar",
                    customer_summary="Tienes un problema con una tarjeta.",
                    category=Category.BLOQUEO_TARJETA,
                    consultation_level=ConsultationLevel.SENSIBLE,
                    confidence=0.66,
                    ambiguous=True,
                    clarification_question=(
                        "¿Se perdió, fue robada, está dañada o tiene un cargo desconocido?"
                    ),
                )
            return ClassificationDecision(
                summary="Sigue sin poder explicar el problema con la tarjeta",
                customer_summary="Tienes un problema con una tarjeta.",
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.55,
                ambiguous=True,
                clarification_question="¿Qué pasó con tu tarjeta?",
                clarification_outcome=ClarificationOutcome.DID_NOT_UNDERSTAND,
            )

        async def embedding(self, text: str):
            return await fake_provider.embedding(text)

        async def embeddings(self, texts: list[str]):
            return await fake_provider.embeddings(texts)

        async def grounded_answer(self, query, chunks):
            return await fake_provider.grounded_answer(query, chunks)

    provider = ComprehensionProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}

        first = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={"turn_id": str(uuid4()), "transcript": "Quiero arreglar lo de mi tarjeta"},
        )
        assert first.json()["next_action"] == "CLARIFY"

        second = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": "No entendí, dime más fácil",
                "is_clarification": True,
            },
        )
        assert second.json()["next_action"] == "CLARIFY"
        assert second.json()["clarification_question"] == "¿Qué pasó con tu tarjeta?"

        third = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={
                "turn_id": str(uuid4()),
                "transcript": "Todavía no entiendo",
                "is_clarification": True,
            },
        )
        result = third.json()["result"]
        assert result["next_action"] == "COMPLETE"
        assert result["resolution_type"] == "HUMAN"
        assert result["identification_status"] == "ANONIMO"
        assert result["intent_status"] == "UNRESOLVED"
        assert "bloquear" not in result["speech_text"].lower()
        assert result["executive"]["title"] == "Tarjetas y Seguridad"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_follow_up_question_reaches_the_classifier_with_its_context(
    client: AsyncClient,
) -> None:
    """ "¿Y los sábados?" is three words and a reference. It has to arrive as both.

    Until 2026-09-05 the dialogue envelope was built only for a clarification the kiosk had
    itself asked for. Every voluntary follow-up reached the classifier as an isolated
    fragment, was embedded as one, and retrieved whatever the corpus had that looked like
    it -- which is what a person experiences as a kiosk with no memory. The realtime model
    keeps the whole exchange in its own conversation; the amnesia was in the backend.
    """
    seen: list[str] = []

    class RecordingProvider:
        async def classify(self, payload: str) -> ClassificationDecision:
            seen.append(payload)
            return ClassificationDecision(
                summary="Consulta el horario de atencion de la sucursal",
                customer_summary="Quieres conocer el horario de atención.",
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.95,
                ambiguous=False,
                standalone_question="¿Cuál es el horario de atención los sábados?",
            )

        async def embedding(self, text: str):
            return await fake_provider.embedding(text)

        async def embeddings(self, texts: list[str]):
            return await fake_provider.embeddings(texts)

        async def grounded_answer(self, query, chunks):
            return await fake_provider.grounded_answer(query, chunks)

    provider = RecordingProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        headers = {"X-Session-Token": token}

        first = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={"turn_id": str(uuid4()), "transcript": "¿Cuáles son los horarios de atención?"},
        )
        assert first.status_code == 200, first.text
        assert first.json()["next_action"] == "COMPLETE"

        # What the browser syncs for the caption strip is also what the backend reads back.
        await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/conversation/messages",
            headers=headers,
            json={
                "messages": [
                    {
                        "item_id": "item-1",
                        "role": "CUSTOMER",
                        "text": "¿Cuáles son los horarios de atención?",
                    },
                    {
                        "item_id": "item-2",
                        "role": "ASSISTANT",
                        "text": "Atendemos de lunes a viernes de 08:30 a 16:30.",
                    },
                ]
            },
        )

        follow_up = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers=headers,
            json={"turn_id": str(uuid4()), "transcript": "¿Y los sábados?"},
        )
        assert follow_up.status_code == 200, follow_up.text

    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    payload = seen[-1]
    assert "recent_exchanges" in payload
    assert "horarios de atención" in payload
    assert "08:30" in payload
    # The answered question is context, never a pending errand: turning it into an active
    # need is how a resolved FAQ ends up on someone's credit ticket.
    assert "resolved_topics" in payload


async def test_the_resolved_restatement_is_what_retrieval_searches_with(
    client: AsyncClient,
) -> None:
    """The classifier already runs every turn, so resolving the reference costs nothing."""
    queries: list[list[str]] = []

    class TrackingProvider:
        async def classify(self, payload: str) -> ClassificationDecision:
            return ClassificationDecision(
                summary="Consulta el horario de la sucursal",
                customer_summary="Quieres conocer el horario de atención.",
                category=Category.CONSULTA_GENERAL,
                consultation_level=ConsultationLevel.GENERAL,
                confidence=0.95,
                ambiguous=False,
                standalone_question="¿Cuál es el horario de atención los sábados?",
            )

        async def embedding(self, text: str):
            return await fake_provider.embedding(text)

        async def embeddings(self, texts: list[str]):
            queries.append(list(texts))
            return await fake_provider.embeddings(texts)

        async def grounded_answer(self, query, chunks):
            queries.append([f"GROUNDING:{query}"])
            return await fake_provider.grounded_answer(query, chunks)

    provider = TrackingProvider()
    orchestrator = OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    try:
        session_id, token = await _session(client)
        response = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/turns",
            headers={"X-Session-Token": token},
            json={"turn_id": str(uuid4()), "transcript": "¿Y los sábados?"},
        )
        assert response.status_code == 200, response.text
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    embedded = [text for batch in queries for text in batch if not text.startswith("GROUNDING:")]
    # Three words reach retrieval as the question they referred to.
    assert any("sábados" in text and "horario" in text for text in embedded)
    # And it is the question the grounder is asked to answer. Asking it to answer "¿y los
    # sábados?" against branch-hours evidence is how a question the corpus does answer came
    # back unsupported.
    grounding = [text for batch in queries for text in batch if text.startswith("GROUNDING:")]
    assert grounding and "sábados" in grounding[0]


class _SensitiveClassifier:
    """Classifies anything as a card block, which is what forces a confirmation round."""

    def __init__(self, summary: str = "Necesitas bloquear tu tarjeta.") -> None:
        self.summary = summary

    async def classify(self, payload: str) -> ClassificationDecision:
        return ClassificationDecision(
            summary="Solicita el bloqueo de una tarjeta",
            customer_summary=self.summary,
            category=Category.BLOQUEO_TARJETA,
            consultation_level=ConsultationLevel.SENSIBLE,
            confidence=0.93,
            ambiguous=False,
        )

    async def embedding(self, text: str):
        return await fake_provider.embedding(text)

    async def embeddings(self, texts: list[str]):
        return await fake_provider.embeddings(texts)

    async def grounded_answer(self, query, chunks):
        return await fake_provider.grounded_answer(query, chunks)


def _orchestrator_with(provider) -> OrchestratorService:
    return OrchestratorService(
        settings=settings_for_tests,
        pii=PIIMaskingService(),
        classifier=ClassificationAgent(settings_for_tests, provider),
        prioritizer=PrioritizationAgent(),
        derivation=DerivationAgent(provider),
        initial_attention=InitialAttentionAgent(
            KnowledgeService(settings_for_tests, provider, answerer=provider)
        ),
    )


async def _pending_confirmation(client: AsyncClient, provider) -> tuple[str, dict, str]:
    app.dependency_overrides[get_orchestrator] = lambda: _orchestrator_with(provider)
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": "Necesito bloquear mi tarjeta"},
    )
    assert turn.status_code == 200, turn.text
    assert turn.json()["next_action"] == "CONFIRM"
    return session_id, headers, turn.json()["requirement_id"]


async def test_a_conditional_yes_does_not_confirm_the_procedure(client: AsyncClient) -> None:
    """ "Sí, pero quiero consultar primero" is a yes to a different question.

    The decision used to be a regular expression in the browser reduced to one boolean, and
    this sentence carried a positive cue and no negative one -- so it opened the identity
    field for someone who had just said they were not ready.
    """

    class Provider(_SensitiveClassifier):
        async def read_confirmation(self, summary: str, transcript: str):
            assert "bloquear" in summary
            assert "consultar primero" in transcript
            return ConfirmationReading(intent=ConfirmationIntent.QUESTION)

    provider = Provider()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        response = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={
                "requirement_id": requirement_id,
                "confirmed": True,
                "transcript": "Sí, pero quiero consultar primero los horarios",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        # Nothing moved: no identity field, and the session is still waiting for an answer.
        assert body["next_action"] == "CONFIRM"
        assert body["status"] == "AWAITING_CONFIRMATION"

        async with TestSession() as db:
            kiosk_session = await db.get(KioskSession, UUID(session_id))
            assert kiosk_session is not None
            # A question is not a correction and must not spend the correction budget.
            assert kiosk_session.correction_count == 0
            requirement = await db.get(Requirement, UUID(requirement_id))
            assert requirement is not None
            assert requirement.confirmation_decision is None
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_correction_travels_with_the_result_instead_of_being_repeated(
    client: AsyncClient,
) -> None:
    """ "No, quería consultar los requisitos" already said what it wanted instead."""

    class Provider(_SensitiveClassifier):
        async def read_confirmation(self, summary: str, transcript: str):
            return ConfirmationReading(
                intent=ConfirmationIntent.CORRECT,
                corrected_request="Quiero conocer los requisitos para un crédito",
            )

    provider = Provider()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        response = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={
                "requirement_id": requirement_id,
                "confirmed": False,
                "transcript": "No, quería consultar los requisitos de un crédito",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["next_action"] == "CAPTURE"
        # The client sends this straight through `POST /turns`; the person says nothing
        # twice. It is their own request as the backend read it, never an invented one.
        assert body["corrected_request"] == "Quiero conocer los requisitos para un crédito"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_plain_yes_still_costs_no_model_call(client: AsyncClient) -> None:
    """The cue tables exist so an ordinary confirmation stays free.

    Reading every reply with a model would put a round trip in the middle of the shortest
    exchange the kiosk has.
    """

    class Provider(_SensitiveClassifier):
        async def read_confirmation(self, summary: str, transcript: str):
            raise AssertionError("un sí llano no debe costar una llamada al modelo")

    provider = Provider()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        response = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={
                "requirement_id": requirement_id,
                "confirmed": True,
                "transcript": "Sí, es correcto",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["next_action"] == "IDENTIFY"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_the_text_channel_keeps_confirming_with_a_button(client: AsyncClient) -> None:
    """No transcript, no reading: the buttons are unambiguous by construction."""

    class Provider(_SensitiveClassifier):
        async def read_confirmation(self, summary: str, transcript: str):
            raise AssertionError("el canal texto no envía transcripción que leer")

    provider = Provider()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        response = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": requirement_id, "confirmed": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["next_action"] == "IDENTIFY"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_retry_of_the_same_confirmation_replays_instead_of_conflicting(
    client: AsyncClient,
) -> None:
    """A dropped response is retried without the client re-asserting a boolean.

    `confirmed` is a hint now, not the decision, so a retry that carries only the words must
    replay the recorded outcome rather than come back as CONFIRMATION_ALREADY_RECORDED.
    """
    provider = _SensitiveClassifier()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        body = {
            "requirement_id": requirement_id,
            "transcript": "Sí, es correcto",
        }
        first = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation", headers=headers, json=body
        )
        assert first.status_code == 200, first.text
        assert first.json()["next_action"] == "IDENTIFY"

        retry = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation", headers=headers, json=body
        )
        assert retry.status_code == 200, retry.text
        assert retry.json()["next_action"] == "IDENTIFY"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_reply_that_contradicts_the_recorded_answer_is_still_refused(
    client: AsyncClient,
) -> None:
    """The replay guard survives the hint becoming optional."""
    provider = _SensitiveClassifier()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        first = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": requirement_id, "transcript": "Sí, es correcto"},
        )
        assert first.status_code == 200, first.text

        contradiction = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={"requirement_id": requirement_id, "transcript": "No"},
        )
        assert contradiction.status_code == 409, contradiction.text
        assert "CONFIRMATION_ALREADY_RECORDED" in contradiction.text
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator


async def test_a_yes_that_raises_something_else_does_not_swallow_it(client: AsyncClient) -> None:
    """ "Sí, y además no reconozco un cargo" is a confirmation carrying a second concern.

    The boolean the browser used to send had nowhere to put the second half, so it was lost
    between the cue table and the endpoint. This turn stays committed to the request that
    was confirmed -- manufacturing a second case out of one clause would be worse -- but the
    concern reaches the trail, where an executive picking the case up can see it.
    """

    class Provider(_SensitiveClassifier):
        async def read_confirmation(self, summary: str, transcript: str):
            return ConfirmationReading(
                intent=ConfirmationIntent.CONFIRM,
                added_need="No reconozco un cargo en mi estado de cuenta",
            )

    provider = Provider()
    try:
        session_id, headers, requirement_id = await _pending_confirmation(client, provider)
        response = await client.post(
            f"/api/v1/kiosk/sessions/{session_id}/confirmation",
            headers=headers,
            json={
                "requirement_id": requirement_id,
                "confirmed": True,
                "transcript": "Sí, y además no reconozco un cargo en mi estado de cuenta",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["next_action"] == "IDENTIFY"
    finally:
        app.dependency_overrides[get_orchestrator] = lambda: test_orchestrator

    async with TestSession() as db:
        events = list(await db.scalars(select(TraceEvent)))
    raised = [event for event in events if event.event_type == "ADDITIONAL_NEED_RAISED"]
    assert len(raised) == 1
    assert "cargo" in raised[0].metadata_json["need"]


async def _reject_first_read_back(client: AsyncClient, opener: str) -> tuple[str, dict]:
    session_id, token = await _session(client)
    headers = {"X-Session-Token": token}
    turn = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={"turn_id": str(uuid4()), "transcript": opener},
    )
    assert turn.status_code == 200, turn.text
    assert turn.json()["consultation_level"] == "SENSIBLE"
    rejected = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/confirmation",
        headers=headers,
        json={"requirement_id": turn.json()["requirement_id"], "confirmed": False},
    )
    assert rejected.json()["next_action"] == "CAPTURE"
    return session_id, headers


async def test_a_same_topic_correction_keeps_the_own_account_floor(client: AsyncClient) -> None:
    """Rejecting the read-back corrects what the person wants, not the fact that they hold an
    account here: the restated credit request must not drop to an anonymous GENERAL answer."""
    session_id, headers = await _reject_first_read_back(
        client, "Tengo mi cuenta aquí hace años y quiero pedir un crédito para mi negocio."
    )
    restated = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "Quisiera saber qué créditos hay y qué papeles piden para un préstamo.",
        },
    )
    assert restated.status_code == 200, restated.text
    body = restated.json()
    assert body["category"] == "SOLICITUD_CREDITO"
    assert body["consultation_level"] == "SENSIBLE"
    assert body["next_action"] == "CONFIRM"


async def test_a_correction_to_another_topic_carries_nothing_over(client: AsyncClient) -> None:
    session_id, headers = await _reject_first_read_back(
        client, "Tengo mi cuenta aquí hace años y quiero pedir un crédito para mi negocio."
    )
    restated = await client.post(
        f"/api/v1/kiosk/sessions/{session_id}/turns",
        headers=headers,
        json={
            "turn_id": str(uuid4()),
            "transcript": "No, solo quería saber el horario de atención.",
        },
    )
    assert restated.status_code == 200, restated.text
    body = restated.json()
    assert body["category"] == "CONSULTA_GENERAL"
    assert body["consultation_level"] == "GENERAL"
