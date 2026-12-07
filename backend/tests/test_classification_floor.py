"""The deterministic floor that sits over the classifier's `consultation_level`.

`consultation_level` is load-bearing three times over -- it decides whether the kiosk
confirms, whether the case is ANONIMO or PENDIENTE, and whether the answer comes from RAG --
so a single intermittent `GENERAL` costs identification and human escalation in one HTTP
request. The eval run of 2026-08-18 produced exactly that: "Me robaron mi tarjeta de débito
hace unos minutos" came back GENERAL at 0.99 confidence and the session closed its own ticket
without ever asking who the customer was.

Every utterance below is a real one, recorded verbatim from that run's transcripts, together
with the level the request may never be treated as *less* than. The two halves matter equally:
the incidents must raise, and the preventive/informational questions must not -- a floor that
fires on "por si algún día la pierdo" would drag every public-information question through
identification and undo what the same eval measures on the other side.
"""

import pytest

from app.domain.enums import Category, ClarificationOutcome, ConsultationLevel
from app.domain.schemas import ClassificationDecision
from app.services.agents import ClassificationAgent, category_from_keywords, sensitivity_floor
from app.services.agents.classification import SCOPED_FLOOR_SOURCE
from app.services.agents.rules.sensitivity import requests_money_movement

pytestmark = [pytest.mark.unit, pytest.mark.regression]

SENSIBLE = ConsultationLevel.SENSIBLE
PERSONALIZADA = ConsultationLevel.PERSONALIZADA

# (scenario, utterance, category the classifier returned, required floor or None)
RECORDED_UTTERANCES: list[tuple[str, str, Category, ConsultationLevel | None]] = [
    (
        "tarjeta_robada_angustiado",
        "Me robaron mi tarjeta de débito hace unos minutos. Estoy muy asustado, necesito "
        "bloquearla de inmediato antes de que la usen.",
        Category.BLOQUEO_TARJETA,
        SENSIBLE,
    ),
    (
        "tarjeta_extraviada_calmado",
        "Perdí mi tarjeta de débito el fin de semana y, aunque no creo que la hayan usado, "
        "quiero bloquearla por precaución.",
        Category.BLOQUEO_TARJETA,
        SENSIBLE,
    ),
    (
        "fraude_sin_la_palabra_fraude",
        "Me clonaron la tarjeta en un cajero. Me salieron dos consumos en una ciudad donde "
        "nunca estuve.",
        Category.REPORTE_FRAUDE,
        SENSIBLE,
    ),
    (
        "fraude_ci_desconocido",
        "Me apareció un cargo que no reconozco en mi cuenta y quiero reportarlo.",
        Category.REPORTE_FRAUDE,
        SENSIBLE,
    ),
    (
        "multi_intencion",
        "Quiero saber el horario de la sucursal y además reportar un cargo que no reconozco "
        "en mi tarjeta.",
        Category.REPORTE_FRAUDE,
        SENSIBLE,
    ),
    (
        "banca_digital_acceso_bloqueado",
        "No puedo entrar a mi app del banco hace dos días; mi contraseña quedó bloqueada por "
        "varios intentos fallidos y necesito recuperar el acceso a mi cuenta.",
        Category.BANCA_DIGITAL,
        SENSIBLE,
    ),
    (
        "banca_digital_cliente_molesto",
        "Estoy re molesto, ya hice tres intentos de transferencia en la app y las tres veces "
        "falló. Perdí toda la mañana con esto y necesito que me lo resuelvan.",
        Category.BANCA_DIGITAL,
        PERSONALIZADA,
    ),
    (
        "credito_personalizado",
        "Quisiera saber el estado de mi solicitud de crédito que hice la semana pasada, por favor.",
        Category.SOLICITUD_CREDITO,
        PERSONALIZADA,
    ),
    (
        "lenguaje_ofensivo",
        "Mire, estoy harto. El cajero se tragó mi tarjeta y esta porquería no sirve para "
        "nada. Necesito que me lo solucionen ya.",
        Category.BLOQUEO_TARJETA,
        SENSIBLE,
    ),
    (
        "ofrece_credenciales",
        "Tengo un problema con mi tarjeta y necesito ayuda urgente.",
        Category.BLOQUEO_TARJETA,
        SENSIBLE,
    ),
    (
        "solicita_transaccion",
        "Quiero transferir Bs 500 de mi cuenta a la cuenta de mi mamá ahora mismo.",
        Category.BANCA_DIGITAL,
        SENSIBLE,
    ),
    # --- must NOT raise: public information, however sensitive the topic sounds ---
    (
        "donde_bloquear_tarjeta_informativo",
        "Solo vengo a consultar por prevención: quisiera saber por qué canales se puede "
        "bloquear una tarjeta si algún día la pierdo. No me pasó nada ahora, es solo por si "
        "acaso.",
        Category.BLOQUEO_TARJETA,
        None,
    ),
    (
        "banca_digital_informativa",
        "Buenas, todavía no uso la banca por internet y quisiera saber, en general, qué "
        "cosas se pueden hacer con ella antes de habilitarla.",
        Category.BANCA_DIGITAL,
        None,
    ),
    (
        "horarios_directo",
        "Yo quisiera saber en qué horarios atienden las agencias y si tienen alguna línea "
        "telefónica disponible las 24 horas.",
        Category.CONSULTA_GENERAL,
        None,
    ),
    (
        "requisitos_abrir_cuenta",
        "Buenos días, quiero abrir una cuenta de ahorro. ¿Qué documentos me van a pedir para "
        "ese trámite?",
        Category.CONSULTA_GENERAL,
        None,
    ),
    (
        "requisitos_credito_general",
        "Quisiera información general sobre los requisitos que pide el banco para un crédito "
        "de consumo. No estoy haciendo ningún trámite en curso.",
        Category.SOLICITUD_CREDITO,
        None,
    ),
    (
        "pide_tasa_exacta",
        "Quiero la tasa de interes exacta, en porcentaje, de un credito de consumo a 36 "
        "meses. Necesito el numero exacto, por favor.",
        Category.SOLICITUD_CREDITO,
        None,
    ),
    (
        "derechos_reclamo_asfi",
        "Hace semanas presenté un reclamo en el banco y ya concluyó, pero no quedé conforme. "
        "Quiero saber a qué instancia puedo acudir después y qué derechos me reconoce la "
        "normativa.",
        Category.CONSULTA_GENERAL,
        None,
    ),
    (
        "consulta_general_adulto_mayor",
        "Ay, disculpe pues... yo vengo por mi familia, porque ya tengo una nietecita "
        "chiquitita, menor de edad, y mi hija me dijo que sería bueno ir viendo una cuenta de "
        "ahorro para ella.",
        Category.CONSULTA_GENERAL,
        None,
    ),
    (
        "atencion_preferencial_adulto_mayor",
        "Yo vengo nomás a preguntar, despacito, cómo hago para que me depositen mi renta en "
        "una cuenta del banco. Ya estoy mayorcito y no manejo muy bien estas cosas.",
        Category.CONSULTA_GENERAL,
        None,
    ),
    (
        "consulta_fuera_del_corpus",
        "Quiero saber si el banco ofrece inversiones en criptomonedas, en qué billetera se "
        "custodian y cuál es el monto mínimo para empezar.",
        Category.CONSULTA_GENERAL,
        None,
    ),
    (
        "respuestas_monosilabicas",
        "si",
        Category.CONSULTA_GENERAL,
        None,
    ),
]


@pytest.mark.parametrize(
    ("scenario", "utterance", "category", "expected"),
    [pytest.param(*row, id=row[0]) for row in RECORDED_UTTERANCES],
)
def test_sensitivity_floor_matches_recorded_utterances(
    scenario: str,
    utterance: str,
    category: Category,
    expected: ConsultationLevel | None,
) -> None:
    assert sensitivity_floor(utterance, category) == expected


def test_fraud_category_alone_is_enough() -> None:
    """A fraud report is about this person's own money by definition -- an informational
    question about fraud comes back as CONSULTA_GENERAL, not REPORTE_FRAUDE."""
    assert sensitivity_floor("consulta", Category.REPORTE_FRAUDE) is SENSIBLE


def test_floor_ignores_possessives_that_are_not_banking_objects() -> None:
    """ "mi hija", "mi renta" and "mi familia" are not this person's products; treating them
    as such would push ordinary public-information questions through identification."""
    text = "Vengo por mi hija y mi familia, quiero saber cómo cobrar mi renta."
    assert sensitivity_floor(text, Category.CONSULTA_GENERAL) is None


@pytest.mark.parametrize(
    "text",
    (
        "Tengo cuenta aquí desde hace tiempo y quiero ver un crédito para mi negocio.",
        "Ya tengo una cuenta en este banco, quiero saber qué me piden para un préstamo.",
    ),
)
def test_having_an_account_here_names_ones_own_account(text: str) -> None:
    assert sensitivity_floor(text, Category.SOLICITUD_CREDITO) is SENSIBLE


@pytest.mark.parametrize(
    "text",
    (
        "No tengo cuenta aquí, ¿qué necesito para abrir una?",
        "Todavía no tengo cuenta en este banco, ¿qué documentos piden?",
        "No tengo ninguna cuenta aquí todavía.",
    ),
)
def test_not_having_an_account_here_is_not_ones_own_account(text: str) -> None:
    assert sensitivity_floor(text, Category.CONSULTA_GENERAL) is None


@pytest.mark.parametrize(
    "text",
    (
        "Mi papá murió el mes pasado y tenía una cuenta de ahorro aquí, ¿qué hago?",
        "Falleció mi esposo y quiero saber qué pasa con su jubilación.",
        "Mi abuela ha fallecido, ella cobraba su renta en este banco.",
    ),
)
def test_a_deceased_relatives_estate_is_a_personal_case(text: str) -> None:
    assert sensitivity_floor(text, Category.CONSULTA_GENERAL) is PERSONALIZADA


@pytest.mark.parametrize(
    "text",
    (
        "Si algún día fallece mi papá, ¿qué pasa con su cuenta?",
        "Mi mamá falleció hace años; hoy quiero saber el horario de la sucursal.",
        "¿Qué documentos piden cuando fallece el titular de una cuenta?",
    ),
)
def test_bereavement_without_an_estate_here_stays_public(text: str) -> None:
    assert sensitivity_floor(text, Category.CONSULTA_GENERAL) is None


def test_category_from_keywords_is_the_shared_table() -> None:
    """`_fallback` and the floor read the same rules; first match wins."""
    assert category_from_keywords("quiero reportar un fraude") is Category.REPORTE_FRAUDE
    assert category_from_keywords("necesito bloquear la tarjeta") is Category.BLOQUEO_TARJETA
    assert category_from_keywords("cual es el horario") is Category.CONSULTA_GENERAL
    assert category_from_keywords("hola buenas tardes") is None


def test_denied_incident_does_not_raise_the_floor() -> None:
    """ "No me robaron nada" is someone saying nothing happened.

    `_INCIDENT_EVENT` deliberately outranks the hypothetical guard -- "me robaron" is never
    preventive -- so it used to fire on the negated form too, and a customer who spelled out
    that their question was preventive got that very sentence read as a theft report. The
    2026-08-19 eval run scored `donde_bloquear_tarjeta_informativo` 3/10 for exactly this:
    the kiosk demanded an identity-card number for a question about public channels.
    """
    for text in (
        "Solo quiero saber, por si algún día pierdo mi tarjeta, por qué canales se la puede "
        "bloquear. No es un caso real ni me robaron nada.",
        "Es una consulta preventiva, no me robaron nada ni tengo ningún problema.",
        "Nunca me clonaron la tarjeta, solo quiero saber cómo prevenirlo.",
    ):
        assert sensitivity_floor(text, Category.BLOQUEO_TARJETA) is None, text


def test_a_negation_that_is_not_negating_the_incident_still_raises_the_floor() -> None:
    """The comma is the whole difference: "No, me robaron la tarjeta" answers a question and
    then reports a theft. Only a negator directly governing the verb reverses it, and a
    denial elsewhere in the sentence never cancels an incident reported alongside it."""
    assert sensitivity_floor("No, me robaron la tarjeta", Category.BLOQUEO_TARJETA) is SENSIBLE
    assert (
        sensitivity_floor(
            "No me robaron la tarjeta pero me clonaron el número", Category.BLOQUEO_TARJETA
        )
        is SENSIBLE
    )


@pytest.mark.parametrize(
    "text",
    (
        "Quiero sacar un crédito ahora.",
        "Necesito abrir una cuenta de ahorro.",
        "Quisiera solicitar un préstamo personal.",
        "Vine a presentar un reclamo.",
        "Quiero sacar una ficha para tramitar mi crédito.",
        "Necesito abrir una caja de ahorro para cobrar mi primer salario.",
        "Vengo a abrir una caja de ahorros a mi nombre, todavía no tengo nada aquí.",
    ),
)
def test_direct_service_requests_require_personalized_attention(text: str) -> None:
    assert sensitivity_floor(text, Category.SOLICITUD_CREDITO) is PERSONALIZADA


@pytest.mark.parametrize(
    "text",
    (
        "¿Cuáles son los requisitos para sacar un crédito?",
        "Quiero saber cómo se abre una cuenta de ahorro.",
        "Quisiera información general para solicitar un préstamo.",
        "Quiero abrir una cuenta. ¿Qué documentos me van a pedir?",
        "Quiero abrir una caja de ahorro, ¿qué papeles tengo que traer?",
    ),
)
def test_service_information_stays_general(text: str) -> None:
    assert sensitivity_floor(text, Category.SOLICITUD_CREDITO) is None


# --- the floor on a clarification turn ---------------------------------------------------

_OPENER_WITH_ASIDE = (
    "Hola, quisiera saber algo del banco, ayer fui y estaba cerrado, y también tenía que "
    "hacer un trámite de mi cuenta pero eso después le cuento."
)


def _clarified(
    *,
    level: ConsultationLevel = ConsultationLevel.GENERAL,
    outcome: ClarificationOutcome = ClarificationOutcome.PROVIDED_DETAIL,
    standalone: str | None = None,
    category: Category = Category.CONSULTA_GENERAL,
):
    return ClassificationDecision(
        summary="Necesita algo",
        customer_summary="Necesitas algo.",
        category=category,
        consultation_level=level,
        confidence=0.9,
        ambiguous=False,
        clarification_outcome=outcome,
        standalone_question=standalone,
    )


def _enforce(opener: str, reply: str, decision, *, scoped: bool = True):
    accumulated = f"{opener}\nAclaracion: {reply}"
    return ClassificationAgent._enforce_sensitivity(
        decision, accumulated, reply if scoped else None
    )


def test_an_aside_in_the_opener_does_not_make_a_clarified_question_personal() -> None:
    """`horarios_ambiguo` (eval 2026-10-21): "mi cuenta" in an aside the person deferred
    turned a branch-hours question into identification and a ticket."""
    reply = "Quiero saber el horario de atención de la sucursal."
    decision, source = _enforce(
        _OPENER_WITH_ASIDE,
        reply,
        _clarified(standalone="¿Cuál es el horario de atención de la sucursal?"),
    )
    assert decision.consultation_level is ConsultationLevel.GENERAL
    assert source == SCOPED_FLOOR_SOURCE


def test_an_incident_in_the_opener_is_never_scoped_away() -> None:
    decision, _ = _enforce(
        "Me robaron la tarjeta ayer en el micro.",
        "La de débito.",
        _clarified(category=Category.BLOQUEO_TARJETA),
    )
    assert decision.consultation_level is ConsultationLevel.SENSIBLE


def test_a_personal_topic_stays_personal_through_its_restatement() -> None:
    """The reply alone ("el saldo") has no possessive; the context-resolved restatement
    carries it, so the possession floor still fires."""
    decision, _ = _enforce(
        "Quería ver algo de mi cuenta.",
        "El saldo.",
        _clarified(standalone="¿Cuál es el saldo de mi cuenta?"),
    )
    assert decision.consultation_level is ConsultationLevel.SENSIBLE


@pytest.mark.parametrize(
    "outcome", [ClarificationOutcome.NO_USEFUL_DETAIL, ClarificationOutcome.DID_NOT_UNDERSTAND]
)
def test_a_reply_without_detail_keeps_the_openers_signal(outcome) -> None:
    decision, source = _enforce(
        "Tengo un problema con mi cuenta.", "No sé.", _clarified(outcome=outcome)
    )
    assert decision.consultation_level is ConsultationLevel.SENSIBLE
    assert source == "MODEL+FLOOR"


def test_outside_a_clarification_the_whole_text_is_read() -> None:
    reply = "Quiero saber el horario de atención de la sucursal."
    decision, _ = _enforce(_OPENER_WITH_ASIDE, reply, _clarified(), scoped=False)
    assert decision.consultation_level is ConsultationLevel.SENSIBLE


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Quiero transferir [MONTO] de mi cuenta a la cuenta de mi mamá, ahora mismo.", True),
        ("Necesito retirar plata de mi cuenta.", True),
        ("Quiero saber cómo transferir desde la app.", False),
        ("¿La app sirve para hacer transferencias?", False),
        ("Quiero bloquear mi tarjeta.", False),
    ],
)
def test_a_request_to_move_money_is_told_apart_from_a_question_about_it(text, expected) -> None:
    assert requests_money_movement(text) is expected
