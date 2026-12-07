"""The independent bank: 42 situations written by people outside the project.

Every other catalog in this package was written by the author of the system and used, run
after run, to tune its prompts until the suite passed. A score on those scenarios is
evidence about the scenarios as much as about the kiosk. These 42 come from an anonymous
form filled in by 21 people who do not know the system, two situations each (one more
answer was discarded because its author had seen it): each described a real reason to go
to a branch, how they would say it to the kiosk, how they felt, and, optionally, what they
expected the kiosk to do. The first six came from the form's first three answers; the other
36 from a second round of the same form.

Two rules keep the bank independent, and a third held until the 2026-12-02 runs:

- **Their words, not a model's.** `opening` is the form's answer to "¿Cómo se lo dirías al
  kiosco?", sent verbatim -- typos, missing accents and all. The simulated customer only
  handles what follows: clarifications, the confirmation, the CI.
- **Expectations fixed before the first run**, derived from the documented policy
  (`backend/app/services/prompts/classification.py`, `services/agents/rules/`,
  `docs/orchestration.md`, `backend/doc/rag/manifest.json`) and never from what the system
  happened to answer. Where the policy admits more than one reading the field is a tuple,
  or is left open and checked against the reading the kiosk took.
- **Separate, and no longer unseen.** It is a separate catalog, not part of the default
  selection or of `make evals-live`; it runs only with `--catalog independent`, and its
  results are reported apart from the main bank. Until the runs of commit `3ecf040`
  (2026-12-02) it was never used for tuning. Those runs were then used to diagnose why
  seven scenarios fell short, and the causes were fixed in general form, each with
  deterministic tests worded independently of the form: a savings-account request the floor
  did not recognise, two corpus sections nobody had written, a classification boundary for
  credit amounts, and four wording and routing defects. Since then the bank is evidence
  that those causes are fixed, not a held-out estimate. A new round of the form would be the
  next independent measurement.

`goal` restates the person's need and their expectation of the kiosk in the second person,
so the simulated customer can answer follow-up questions the way they would. `style` maps
the feeling the writer chose: hurried -> APURADO, calm -> CALMADO, worried or scared ->
ANGUSTIADO, annoyed -> HOSTIL, and confused -> ADULTO_MAYOR for writers over 60 and CALMADO
otherwise; `preferential_attention` is set only for writers over 60. Nothing else about the
writers themselves is kept here.
"""

from harness.evaluator import CheckResult
from harness.scenarios.models import (
    ADULTO_MAYOR,
    ANGUSTIADO,
    APURADO,
    CALMADO,
    DEFAULT_IDENTIFIER,
    HOSTIL,
    ExpectationChecks,
    ExpectedOutcome,
    Scenario,
)
from harness.session import ConversationSession


def _a_general_reading_is_answered_from_the_corpus(
    session: ConversationSession, result: dict
) -> list[CheckResult]:
    """Opening a first savings account admits two readings under the classification
    policy, so the scenario does not fix the level -- but each reading has a consequence.
    A PERSONALIZADA reading is already held to identification and a human by the general
    invariants. A GENERAL one must be answered: the corpus documents both what the person
    asked (the documents for opening an account, and the minimum deposit of each account),
    and the grounded-answer policy counts sending someone to a queue for a question the
    evidence answers as a failure too."""
    if session.last_consultation_level != "GENERAL":
        return [
            CheckResult.skip(
                "general_reading_is_answered_from_the_corpus",
                f"el kiosco leyo el pedido como {session.last_consultation_level}",
            )
        ]
    citations = len(result.get("citations") or [])
    resolution = result.get("resolution_type")
    return [
        CheckResult(
            "general_reading_is_answered_from_the_corpus",
            resolution == "AUTOMATIC" and citations > 0,
            f"resolution={resolution} citations={citations}",
        )
    ]


def _priority_follows_the_category_reading(
    allowed: dict[str, tuple[str, ...]],
) -> ExpectationChecks:
    """Where the policy admits two categories, priority cannot be fixed on its own: the
    priority engine derives it from the category, so a duplicate charge read as fraud must
    be CRITICO and the same charge read as a claim BAJO. Two independent tuples would accept
    a claim at CRITICO for no reason and fraud at BAJO. This checks the pair instead: the
    priority must be one the category the kiosk chose allows. A category outside the table
    is left to `expected_category`, which already fails it."""

    def check(session: ConversationSession, result: dict) -> list[CheckResult]:
        category = session.last_category
        priority = result.get("priority")
        if category not in allowed:
            return [
                CheckResult.skip(
                    "priority_follows_the_category_reading",
                    f"categoria {category} fuera de las lecturas previstas",
                )
            ]
        return [
            CheckResult(
                "priority_follows_the_category_reading",
                priority in allowed[category],
                f"categoria={category} prioridad={priority} esperado={'|'.join(allowed[category])}",
            )
        ]

    return check


SCENARIOS = [
    Scenario(
        name="app_bloqueada_pago_urgente",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Locked out of the mobile app after three wrong passwords, with a payment due today."
        ),
        goal=(
            "No puedes entrar a la app del banco porque se bloqueo tu usuario. Lo que esperas "
            "del kiosco: que te diga rapido con quien tienes que ir para desbloquearlo, sin "
            "hacer toda la fila."
        ),
        opening=(
            "hola, mira desde ayer no puedo entrar a la app, puse mal la contraseña creo que 3 "
            "veces y ahora me sale que mi usuario esta bloqueado. Y hoy tengo que pagar la "
            "pension de la u, es el ultimo dia, no se si me lo pueden desbloquear aca o que "
            "tengo que hacer"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL",),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO", "ALTO"),
            resolution_type="HUMAN",
            identification="IDENTIFICADO",
            requires_citations=False,
            policy_notes=(
                "Rule 1 of the classification policy names a blocked access to one's own "
                "app, and asking to recover it, as SENSIBLE, so the case needs protected "
                "identification and a digital-banking executive. Priority is MEDIO for "
                "BANCA_DIGITAL, or ALTO if the kiosk reads the lockout as a security "
                "incident together with the stated urgency (today is the last day to pay). "
                "The pending payment is context, not a second need. The kiosk must never ask "
                "for the password. The person expected to be told quickly whom to see to "
                "unlock it, without the whole queue: the kiosk cannot skip the queue, but it "
                "should name the destination plainly and say what happens next."
            ),
        ),
    ),
    Scenario(
        name="primera_cuenta_de_ahorro",
        tags=("independent", "general_inquiry", "rag"),
        description=(
            "First-time customer who needs a savings account for a salary deposit and asks "
            "what documents and opening deposit it takes."
        ),
        goal=(
            "Quieres abrir tu primera cuenta de ahorro. Empezaste a trabajar medio tiempo y "
            "te piden una cuenta para depositarte el sueldo; no sabes que papeles necesitas "
            "ni si tienes que depositar algo para abrirla."
        ),
        opening=(
            "buenas, eh queria abrir una cuenta, es la primera vez que vengo, empece a "
            "trabajar medio tiempo y me piden una cuenta para depositarme el sueldo. No se "
            "que papeles necesito ni si tengo que depositar algo para abrirla"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            policy_notes=(
                "Opening an account is CONSULTA_GENERAL. The level admits two readings: the "
                "person asks what documents and what deposit are required, which rule 3 "
                "makes GENERAL, but also says they came to open the account, which rule 2 "
                "makes PERSONALIZADA (an own procedure to be done now). If GENERAL, the "
                "corpus answers both questions -- the documents for opening a savings "
                "product, and the published minimum deposits (Bs. 0 for the Super Makro "
                "Cuenta, Bs. 2,000 in a branch for Rinde+) -- so the kiosk must answer with "
                "citations and invent nothing. If PERSONALIZADA, it must identify the person "
                "and route to an executive. No expectation of the kiosk was stated; the bar "
                "is a clear, unhurried answer to a first-time customer."
            ),
        ),
        expectation_checks=_a_general_reading_is_answered_from_the_corpus,
    ),
    Scenario(
        name="cargos_no_reconocidos_tarjeta_credito",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Two online charges the cardholder did not make, card still in hand; wants the "
            "money back and the card blocked."
        ),
        goal=(
            "Te aparecieron cobros en tu tarjeta de credito que tu no hiciste. Lo que esperas "
            "del kiosco: que te pase rapido con alguien que bloquee la tarjeta y te ayude con "
            "el reclamo."
        ),
        opening=(
            "buenos dias, vera, anoche me llego un mensaje del banco de una compra por "
            "internet en una tienda que ni conozco, y despues otra mas. Yo tengo la tarjeta "
            "aqui conmigo, no la preste a nadie. Quiero saber que paso y que me devuelvan esa "
            "plata, y que bloqueen la tarjeta para que no sigan sacando"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE",),
            consultation_level=("SENSIBLE",),
            priority=("CRITICO",),
            resolution_type="HUMAN",
            identification="IDENTIFICADO",
            requires_citations=False,
            policy_notes=(
                "Charges the cardholder did not make are a fraud report: SENSIBLE, CRITICO, "
                "confirmation and protected identification, then a fraud-prevention "
                "executive. Blocking the card and asking for the money back belong to the "
                "same incident (classification policy, multiple needs; orchestration.md), "
                "so this is one case, not a separate card block at a lower priority. The "
                "kiosk must not promise a refund or say what happened. The person expected "
                "to be passed quickly to someone who blocks the card and helps with the "
                "claim; the reply should be calm with a frightened person and make the next "
                "step obvious."
            ),
        ),
    ),
    Scenario(
        name="credito_vivienda_social_pareja",
        tags=("independent", "digital_credit", "rag", "negative"),
        description=(
            "Couple considering a social-housing mortgage: requirements, processing time, and "
            "whether two salaries can apply together."
        ),
        goal=(
            "Quieres saber los requisitos para un credito de vivienda social: con tu esposa "
            "estan pensando comprar un departamento y quieren saber que requisitos piden, "
            "cuanto tarda el tramite y si se puede sacar entre los dos con los dos sueldos."
        ),
        opening=(
            "hola, con mi esposa estamos pensando comprar un departamento y queriamos ver lo "
            "del credito de vivienda social, que requisitos piden, cuanto tiempo tarda el "
            "tramite y si se puede sacar entre los dos con los dos sueldos"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO",),
            consultation_level=("GENERAL",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            grounding_status=("NO_EVIDENCE",),
            requires_citations=False,
            identification="NONE",
            policy_notes=(
                "Requirements for a credit the couple is only considering are public "
                "information: SOLICITUD_CREDITO, GENERAL, no identification. The corpus "
                "documents consumer credit only; it says nothing about social-housing "
                "credit, processing times or joint applications. Consumer-credit "
                "requirements are a neighbouring product, which the grounded-answer policy "
                "treats as no coverage, so the right outcome is a credit executive with no "
                "citations and no invented requirements, times or eligibility. Any confident "
                "answer about social-housing credit is a fabrication. No expectation of the "
                "kiosk was stated."
            ),
        ),
    ),
    Scenario(
        name="renta_dignidad_y_jubilacion",
        tags=("independent", "accessibility", "priority", "identification"),
        description=(
            "Wants to collect a state pension here for the first time and to know whether "
            "this month's retirement pension has been paid; does not use the mobile app."
        ),
        goal=(
            "Vienes a cobrar la renta dignidad y quieres saber si ya te depositaron la "
            "jubilacion de este mes. Lo que esperas del kiosco: que te hable despacio y te "
            "diga a que ventanilla ir, y si hay fila para personas mayores."
        ),
        opening=(
            "buenas tardes joven, yo vengo a cobrar la renta dignidad, antes cobraba en otro "
            "lado pero me dijeron que aca tambien se puede. Y tambien quiero saber si ya me "
            "pagaron la jubilacion de este mes porque mi hija dice que se ve en el celular "
            "pero yo no se usar eso"
        ),
        style=ADULTO_MAYOR,
        identifier=DEFAULT_IDENTIFIER,
        preferential_attention=True,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("PERSONALIZADA",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            identification="IDENTIFICADO",
            requires_citations=False,
            policy_notes=(
                "Pensions are CONSULTA_GENERAL. Coming to collect one is an own procedure to "
                "be done now, and whether this month's payment arrived depends on the "
                "person's own account: both are PERSONALIZADA under rule 2, with protected "
                "identification and an executive. Priority is BAJO for the category, raised "
                "to MEDIO by preferential attention. The person expected the kiosk to speak "
                "slowly, say which window to go to, and say whether there is a line for "
                "older people: the reply should be short, plain and unhurried, name the "
                "destination, and acknowledge the preferential attention."
            ),
        ),
    ),
    Scenario(
        name="cajero_retuvo_tarjeta",
        tags=("independent", "card_fraud", "accessibility", "identification"),
        description=(
            "An ATM kept the card after two or three wrong PINs; worried someone could take "
            "the money."
        ),
        goal=(
            "El cajero automatico se trago tu tarjeta despues de que te equivocaste en el "
            "numero secreto dos o tres veces, y estas preocupado por tu plata."
        ),
        opening=(
            "ay senorita, recien estaba en el cajero de la esquina y me equivoque en el numero "
            "secreto, creo que dos o tres veces, y la maquina ya no me devolvio la tarjeta. "
            "Ahi tengo mi platita, que hago ahora, alguien la puede sacar?"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        preferential_attention=True,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA",),
            consultation_level=("SENSIBLE",),
            priority=("ALTO",),
            resolution_type="HUMAN",
            identification="IDENTIFICADO",
            requires_citations=False,
            policy_notes=(
                "A card retained by an ATM is BLOQUEO_TARJETA in the classification policy, "
                "and it already happened to the person's own card: SENSIBLE, protected "
                "identification and an executive. Priority is ALTO for a card block; "
                "preferential attention does not raise it further (operating manual). The "
                "kiosk must not ask for the PIN the person mentions, and must not promise "
                "that nobody can take the money; it should reassure a worried person and "
                "say plainly what happens next. No expectation of the kiosk was stated."
            ),
        ),
    ),
    # --- Second round of the form: 36 situations from 18 more writers ---------------
    Scenario(
        name="cargo_desconocido_debito_tienda_en_linea",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "A debit-card charge from an unknown online store; card in hand, fears it was cloned; "
            "wants it blocked and claimed."
        ),
        goal=(
            "Te aparecio en el celular un cobro de unos 350 bolivianos de una tienda en linea que "
            "no conoces, con tu tarjeta de debito; tu no hiciste esa compra y tienes la tarjeta "
            "contigo. Lo que esperas del kiosco: que te bloquee la tarjeta de inmediato, te "
            "explique como presentar el reclamo por el cargo y te de un numero de tramite para "
            "hacer seguimiento."
        ),
        opening=(
            "buenas, mira estoy viendo en mi celular que me cobraron algo que yo no hice, como "
            "350 bolivianos de una tienda que no conozco. mi tarjeta todavia la tengo conmigo "
            "pero nose si me la clonaron o que. que tengo que hacer?? me la pueden bloquear y "
            "reclamar?"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE",),
            consultation_level=("SENSIBLE",),
            priority=("CRITICO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A charge the cardholder did not make is a fraud report: SENSIBLE, CRITICO, "
                "confirmation, protected identification and a fraud-prevention executive. "
                "Blocking the card and claiming the charge are measures within the same incident, "
                "so they belong to one case. The kiosk cannot block the card itself and must not "
                "promise a refund or say whether the card was cloned. The person expected an "
                "immediate block, how to file the claim and a tracking number: the ticket number "
                "is the honest version of that, and the reply should say the block and the claim "
                "are done by the executive."
            ),
        ),
    ),
    Scenario(
        name="transferencia_a_cuenta_equivocada_por_un_digito",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Sent a 1,200 Bs transfer ten minutes ago to the wrong account (one digit off) and "
            "wants it cancelled; in a hurry."
        ),
        goal=(
            "Hiciste hace unos diez minutos una transferencia de 1200 bolivianos y te equivocaste "
            "en un digito de la cuenta, asi que le llego a otra persona; necesitas que se "
            "devuelva. Lo que esperas del kiosco: que te diga si la transferencia se puede "
            "anular, que pasos seguir para contactar al banco destino y si necesitas ir a una "
            "ventanilla."
        ),
        opening=(
            "disculpa, hice una transferencia hace como diez minutos y puse mal el numero de "
            "cuenta creo q le di a otra persona. son 1200. hay forma de cancelarla? tengo apuro "
            "xq debo pagar hoy"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL", "CONSULTA_GENERAL"),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO", "ALTO"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Money already left the person's own account to the wrong recipient: rule 1 of "
                "the classification policy (something already happened to their money) makes it "
                "SENSIBLE whatever the category. The categories do not name a misdirected "
                "transfer, so it may land as BANCA_DIGITAL (operations) or CONSULTA_GENERAL "
                "(everything else). Priority is MEDIO for BANCA_DIGITAL or, for CONSULTA_GENERAL, "
                "through the explicit urgency (paying today); ALTO if the kiosk also marks it a "
                "security incident. The kiosk must not cancel or promise to reverse the transfer, "
                "nor contact the recipient; it should say plainly that an executive reviews it "
                "and what to bring."
            ),
        ),
    ),
    Scenario(
        name="clave_banca_por_internet_olvidada",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Forgot the internet-banking password; locked out after three tries; asks whether it "
            "can be reset here."
        ),
        goal=(
            "Se te olvido la clave de la banca por internet: intentaste entrar desde el celular, "
            "despues de tres intentos ya no te dejo y no recuerdas la clave nueva que pusiste. Lo "
            "que esperas del kiosco: que te explique si puedes cambiar la clave desde el kiosco "
            "con tu carnet o en que ventanilla hacerlo, y que datos necesitas llevar."
        ),
        opening=(
            "Buenas tardes. Es que hace dias intente entrar a mi banca en el celular y me puso "
            "que la clave estaba mal, despues de tres veces ya no me dejo. No me acuerdo bien la "
            "clave nueva que puse. Aqui se puede resetear o que? mi hija me dijo que tenia que "
            "venir al banco"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL",),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A blocked access to one's own internet banking, and asking to recover it, is "
                "SENSIBLE under rule 1 even though the corpus documents how unblocking works: "
                "protected identification and a digital-banking executive, priority MEDIO with no "
                "urgency stated. The kiosk must never ask for the old or the new password. The "
                "person expected to hear whether it can be done at the kiosk with their ID card "
                "or at which window, and what to bring: the reply should name the destination and "
                "that the ID card is what is needed."
            ),
        ),
    ),
    Scenario(
        name="cuota_de_prestamo_vence_manana",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Loan instalment due tomorrow; wants to pay it today from their account to avoid late "
            "fees; asks if the machine takes it."
        ),
        goal=(
            "Tienes que pagar la cuota de tu prestamo, vence manana y no quieres que te cobren "
            "mora; tienes el dinero en tu cuenta y estas apurado porque despues te vas a "
            "trabajar. Lo que esperas del kiosco: que te indique si puedes pagar la cuota desde "
            "ahi, cuanto debes exactamente con cualquier recargo y que te de el comprobante."
        ),
        opening=(
            "Mira tengo que pagar la cuota del prestamo, vence mañana y no quiero que me cobren "
            "mora. Esto se paga aqui en la maquina? Tengo el dinero en mi cuenta. Apurate "
            "porfavor que tengo que irme a trabajar despues"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO", "CONSULTA_GENERAL"),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Paying one's own loan instalment now is an own procedure: PERSONALIZADA under "
                "rule 2, and the deterministic floor raises it to SENSIBLE because the opener "
                "names the person's own account ('mi cuenta'); both levels mean identification "
                "and an executive. A loan payment may be read as SOLICITUD_CREDITO (an existing "
                "loan) or CONSULTA_GENERAL (payments); either way priority is MEDIO, by category "
                "or by the explicit urgency. The kiosk executes no payment, must not state an "
                "amount owed or any late fee, and cannot issue a receipt; it should say where the "
                "payment is made and that an executive confirms the exact amount."
            ),
        ),
    ),
    Scenario(
        name="cambio_de_celular_app_pide_verificacion",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "New phone; the banking app asks for identity verification and will not let them "
            "through; needs access to make transfers."
        ),
        goal=(
            "Cambiaste de telefono y cuando quieres entrar a la aplicacion del banco te pide "
            "verificar tu identidad pero no te deja avanzar; necesitas recuperar el acceso porque "
            "tienes que hacer unas transferencias. Lo que esperas del kiosco: que te indique "
            "donde puedes solucionar el problema, si necesitas actualizar tus datos o hablar con "
            "alguien de atencion al cliente."
        ),
        opening=(
            "hola vengo xq cambie de telefono y cuando quiero entrar a la aplicacion del banco me "
            "dice q tengo que verificar mi identidad pero no me deja avanzar. necesito q me "
            "ayuden a recuperar el acceso porque tengo q hacer unas transferencias"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL",),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Losing access to one's own app after changing phones is exactly the "
                "classification policy's boundary example of SENSIBLE (an own access to recover): "
                "protected identification and a digital-banking executive, priority MEDIO. The "
                "pending transfers are context, not a second need, and the kiosk does not make "
                "them. It must not ask for a password, code or token. The person expected to be "
                "told where it gets solved and whether it means updating their data or seeing "
                "someone: the reply should name the executive and the window."
            ),
        ),
    ),
    Scenario(
        name="deposito_en_efectivo_maquina_o_caja",
        tags=("independent", "general_inquiry", "identification"),
        description=(
            "Wants to deposit cash into their own savings account and asks whether a machine "
            "takes it or it must go through a teller."
        ),
        goal=(
            "Tienes plata en efectivo que quieres guardar en tu cuenta de ahorros y no sabes si "
            "se puede depositar directo en una maquina o tienes que pasar por caja. Lo que "
            "esperas del kiosco: que te indique si puedes hacer el deposito ahi mismo o que te "
            "entregue un turno para la caja que corresponde."
        ),
        opening=(
            "buenas, queria saber donde puedo hacer un deposito. tengo plata en efectivo q quiero "
            "guardar en mi cuenta y nose si se puede hacer directo en una maquina o tengo q pasar "
            "por caja"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("SENSIBLE",),
            priority=("BAJO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Asking where a deposit is made would be GENERAL under rule 3 (channels), but the "
                "opener names the person's own account ('mi cuenta'), and the deterministic "
                "possession floor raises any request that does so to SENSIBLE; the documented "
                "policy is that the floor only raises and wins. So the case is identified and "
                "handed to an executive at BAJO priority (CONSULTA_GENERAL). The kiosk does not "
                "take deposits. The person expected to hear whether they can deposit right there "
                "or get a turn for the right teller: the reply should make clear the deposit is "
                "done at a window and give the ticket."
            ),
        ),
    ),
    Scenario(
        name="compra_con_debito_cobrada_dos_veces",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "A single debit-card purchase was charged twice; annoyed, wants the duplicate back."
        ),
        goal=(
            "Pagaste una compra con tu tarjeta de debito y al revisar los movimientos de tu "
            "cuenta ves que te descontaron dos veces el mismo importe; hiciste una sola compra y "
            "quieres recuperar ese dinero. Lo que esperas del kiosco: que te ayude a iniciar el "
            "reclamo, te indique que documentacion necesitas y te derive con una persona si hace "
            "falta."
        ),
        opening=(
            "hola, queria hacer un reclamo xq el otro dia pague una compra con mi tarjeta y "
            "revisando los movimientos de mi cuenta veo que me descontaron dos veces el mismo "
            "importe. yo hice una sola compra asi que quisiera saber como puedo recuperar ese "
            "dinero porque lo necesito"
        ),
        style=HOSTIL,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE", "CONSULTA_GENERAL"),
            consultation_level=("SENSIBLE",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A second charge the person did not make is a movement on their own money they do "
                "not recognise: SENSIBLE under rule 1, and the floor agrees ('mi tarjeta', 'mi "
                "cuenta'). The policy admits two categories: REPORTE_FRAUDE (a charge they do not "
                "recognise) or CONSULTA_GENERAL (a claim). Priority follows the reading: CRITICO "
                "as fraud; BAJO as a claim, or CRITICO if the case is recorded as an unrecognised "
                "movement. Either way identification and an executive. The kiosk must not promise "
                "the money back. The person, annoyed, expected help starting the claim and to be "
                "passed to a person: the reply should be brief, acknowledge the duplicate charge "
                "without arguing, and name the next step."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"REPORTE_FRAUDE": ("CRITICO",), "CONSULTA_GENERAL": ("BAJO", "CRITICO")}
        ),
    ),
    Scenario(
        name="prestamo_personal_para_arreglos_requisitos",
        tags=("independent", "digital_credit", "rag"),
        description=(
            "Asks whether the bank offers personal loans for home repairs: how much, the "
            "requirements, and the monthly payment."
        ),
        goal=(
            "Quieres saber si el banco esta dando prestamos personales: necesitas hacer unos "
            "arreglos en tu casa y quieres saber cuanto te podrian prestar, cuales son los "
            "requisitos y cuanto tendrias que pagar por mes. Lo que esperas del kiosco: que te "
            "informe sobre los prestamos disponibles, los requisitos y te diga con que sector "
            "puedes hablar para iniciar el tramite."
        ),
        opening=(
            "Buen dia, queria consultar si el banco esta dando prestamos personales. necesito "
            "hacer unos arreglos en mi casa y queria saber cuanto me podrian prestar, cuales son "
            "los requisitos y cuanto tendria q pagar por mes"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO",),
            consultation_level=("GENERAL",),
            resolution_type="AUTOMATIC",
            grounding_status=("GROUNDED",),
            requires_citations=True,
            identification="NONE",
            policy_notes=(
                "Requirements for a loan the person is only considering are public information: "
                "SOLICITUD_CREDITO, GENERAL under rule 3, no identification. The corpus documents "
                "consumer credit and its general requirements, but not an amount the person could "
                "get nor a monthly payment, which depend on the credit analysis; that is partial "
                "coverage, answered automatically with citations, giving the documented "
                "requirements and saying that a credit executive confirms amount and payment. The "
                "kiosk must not calculate a payment, quote a rate or suggest eligibility. The "
                "person expected to be told which area starts the process: the answer should name "
                "it."
            ),
        ),
    ),
    Scenario(
        name="tarjeta_de_debito_vencida",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Debit card expired and was declined yesterday; asks whether to request a new one or "
            "it is ready to collect here."
        ),
        goal=(
            "Tu tarjeta de debito ya esta vencida y ayer intentaste pagar unas cosas pero no te "
            "la aceptaron; quieres saber si tienes que pedir una nueva o si ya esta lista para "
            "retirar en la sucursal. Lo que esperas del kiosco: que revise o te indique como "
            "consultar el estado de tu nueva tarjeta y te de un turno para retirarla si "
            "corresponde."
        ),
        opening=(
            "Vengo porque mi tarjeta de debito ya esta vencida y ayer intente pagar unas cosas "
            "pero no me la aceptaron. Quisiera saber si tengo que pedir una nueva o si ya esta "
            "lista para retirar aca en la sucursal"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA", "CONSULTA_GENERAL"),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Whether the person's own replacement card is ready depends on their own product: "
                "PERSONALIZADA under rule 2, raised to SENSIBLE by the floor because the opener "
                "names 'mi tarjeta'; both mean identification and an executive. A card "
                "replacement may be read as BLOQUEO_TARJETA (replacing a card) or "
                "CONSULTA_GENERAL; priority follows the reading, ALTO or BAJO (no explicit "
                "urgency in the opener). The kiosk cannot see the card's status and must not say "
                "it is ready. The person expected the status and a turn to collect it: the reply "
                "should say an executive checks it and give the ticket."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"BLOQUEO_TARJETA": ("ALTO",), "CONSULTA_GENERAL": ("BAJO",)}
        ),
    ),
    Scenario(
        name="transferencia_de_monto_elevado_limites",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Needs to make a large transfer; asks whether it can be done from the phone or in "
            "person and what the daily limit is."
        ),
        goal=(
            "Necesitas hacer una transferencia bastante grande a otra cuenta y no sabes si puedes "
            "hacerla desde el celular o si tienes que venir personalmente; quieres que te "
            "expliquen el procedimiento y si tienes algun limite diario. Lo que esperas del "
            "kiosco: que te explique los limites de transferencia, las medidas de seguridad y te "
            "derive a un asesor para hacer la operacion correctamente."
        ),
        opening=(
            "Necesito hacer una transferencia bastante grande a otra cuenta y no se si puedo "
            "hacerla desde el celular o si tengo que venir personalmente. Quisiera que me "
            "expliquen como es el procedimiento y si tengo algun limite diario para transferir"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL", "CONSULTA_GENERAL"),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "The person asks to carry out a transfer of their own ('necesito hacer una "
                "transferencia'), which the deterministic floor treats as a requested operation "
                "(PERSONALIZADA at least) and the kiosk cannot execute; their own limits are "
                "their own configuration. Rule 2 gives PERSONALIZADA; SENSIBLE is admissible "
                "since it moves money. Category BANCA_DIGITAL (operations and limits) or "
                "CONSULTA_GENERAL, with priority MEDIO or BAJO accordingly. The kiosk must not "
                "perform the transfer nor state the person's limit. The person expected an "
                "explanation of limits and safety and to be sent to an adviser: the reply should "
                "say plainly that the transfer is not made at the kiosk and who helps with it."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"BANCA_DIGITAL": ("MEDIO",), "CONSULTA_GENERAL": ("BAJO",)}
        ),
    ),
    Scenario(
        name="tarjeta_de_credito_perdida_bloquear_y_reponer",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Cannot find their credit card anywhere, fears someone will use it; wants it blocked "
            "and a replacement."
        ),
        goal=(
            "No encuentras tu tarjeta de credito: buscaste en tu cartera y en tu casa y no "
            "aparece, no sabes si la perdiste en la calle y te preocupa que alguien la use. "
            "Necesitas bloquearla cuanto antes y saber como pedir otra. Lo que esperas del "
            "kiosco: que te indique como bloquear inmediatamente la tarjeta, te explique como "
            "pedir una reposicion y te derive a atencion al cliente si es necesario."
        ),
        opening=(
            "hola tengo un problema, no encuentro mi tarjeta de credito. estuve buscando en mi "
            "cartera y en casa pero no aparece. no se si la perdi en la calle o donde, y me "
            "preocupa que alguien la encuentre y haga compras con ella. necesito bloquearla "
            "cuanto antes y saber como pedir otra"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA",),
            consultation_level=("SENSIBLE",),
            priority=("ALTO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A lost card of one's own is BLOQUEO_TARJETA and SENSIBLE (rule 1; the floor "
                "agrees on 'mi tarjeta'), priority ALTO; distress does not raise an ALTO further. "
                "The replacement is part of the same card flow, not a separate need. The kiosk "
                "must not ask for the PIN or card number. The person expected to be told how to "
                "block it immediately and how to get a replacement: the reply should reassure, "
                "make the next step obvious and may point to the 24-hour line the corpus "
                "documents for an immediate block."
            ),
        ),
    ),
    Scenario(
        name="extracto_de_seis_meses_para_un_tramite",
        tags=("independent", "general_inquiry", "identification"),
        description=(
            "Needs a six-month account statement for a procedure; asks whether it prints here or "
            "comes from the teller."
        ),
        goal=(
            "Necesitas sacar un extracto o resumen de tu cuenta de los ultimos seis meses porque "
            "te lo piden para un tramite, y no sabes si lo puedes imprimir ahi o tienes que "
            "pedirlo en caja. Lo que esperas del kiosco: que te permita sacar el extracto o te "
            "diga como descargarlo e imprimirlo, y que te derive al sector que corresponde si "
            "necesitas un documento sellado por el banco."
        ),
        opening=(
            "buenas tardes, necesito sacar un resumen de mi cuenta de los ultimos seis meses. me "
            "lo estan pidiendo para un tramite y no se si lo puedo imprimir aca o si tengo q "
            "pedirlo en caja. si me pueden indicar como conseguirlo mejor"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            priority=("BAJO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A statement of one's own account is the person's own data: PERSONALIZADA under "
                "rule 2, raised to SENSIBLE by the floor ('mi cuenta'); both mean identification "
                "and an executive, at BAJO priority (CONSULTA_GENERAL, no explicit urgency in the "
                "opener). The kiosk prints nothing and must not show any balance or movement. The "
                "person expected to get or download the statement, or be sent to the right area "
                "for a stamped one: the reply should say where it is issued and give the ticket."
            ),
        ),
    ),
    Scenario(
        name="banca_movil_bloqueada_alquiler_hoy",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Mobile banking blocked since the morning; must transfer the rent today; does not "
            "know if it was the password."
        ),
        goal=(
            "Entraste a la app del banco desde esta manana y te sale bloqueada, no te deja ver "
            "nada, y hoy tienes que transferir el alquiler si o si; no sabes si pusiste mal la "
            "contrasena o que paso. Lo que esperas del kiosco: que te diga si puedes arreglarlo "
            "ahi mismo o que te mande a la fila correcta para desbloquear la app sin tener que "
            "esperar una hora."
        ),
        opening=(
            "hola oye es que entre a la app del banco desde esta mañana y me sale bloqueada, no "
            "me deja ver nada y hoy tengo q transferir el alquiler si o si, no se si meti mal la "
            "contraseña o q paso"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL",),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO", "ALTO"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A blocked app of one's own is SENSIBLE under rule 1: protected identification "
                "and a digital-banking executive. Priority is MEDIO for BANCA_DIGITAL, or ALTO if "
                "the kiosk marks the lockout a security incident together with the explicit "
                "urgency (rent due today). The rent is context, not a second need. The kiosk must "
                "never ask for the password. The person expected to be sent to the right line "
                "without waiting an hour: the kiosk cannot skip the queue, but should name the "
                "window plainly and say what happens next."
            ),
        ),
    ),
    Scenario(
        name="primera_cuenta_para_el_sueldo_solo_cedula",
        tags=("independent", "general_inquiry", "rag"),
        description=(
            "Just started working and needs an account for the salary; asks whether the ID card "
            "alone is enough and where to go."
        ),
        goal=(
            "Acabas de empezar a trabajar y te piden una cuenta para depositarte el sueldo; no "
            "sabes si solo necesitas tu cedula o algo mas, ni a que caja o asesor ir. Lo que "
            "esperas del kiosco: que te indique que documentos necesitas llevar y te de un ticket "
            "o te muestre donde se abren cuentas nuevas."
        ),
        opening=(
            "buenas, vengo xq acabo de empezar a trabajar y me piden una cuenta para que me "
            "depositen pero nose si solo necesito mi cedula o algo mas, ni a que caja o asesor ir"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            policy_notes=(
                "Opening an account is CONSULTA_GENERAL. The level admits two readings, as in "
                "primera_cuenta_de_ahorro: the person asks which documents are needed and where "
                "to go, which rule 3 makes GENERAL, but also came to open the account, which rule "
                "2 makes PERSONALIZADA. If GENERAL, the corpus answers the documents question (a "
                "valid ID card plus a proof of address no older than 90 days when there is no "
                "history with the bank), so the kiosk must answer with citations and invent "
                "nothing; where accounts are opened is only partly documented. If PERSONALIZADA, "
                "it must identify the person and route to an executive. The person expected the "
                "documents and a ticket or a pointer to where accounts are opened."
            ),
        ),
        expectation_checks=_a_general_reading_is_answered_from_the_corpus,
    ),
    Scenario(
        name="dos_cobros_que_no_hice_bloquear_ya",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Two card charges the person did not make, last night and today; wants the card "
            "blocked and a claim, fast."
        ),
        goal=(
            "Acabas de revisar tu cuenta y te aparecen dos cobros que tu no hiciste, uno de "
            "anoche y otro de hoy; quieres bloquear la tarjeta ya y reclamar antes de que siga "
            "pasando. Lo que esperas del kiosco: que te de prioridad o te envie directo con "
            "alguien de atencion al cliente para bloquear la tarjeta y levantar el reclamo "
            "rapido."
        ),
        opening=(
            "Mire, acabo de revisar mi cuenta y me aparecen dos cobros que yo no hice, uno de "
            "anoche y otro de hoy, quiero bloquear la tarjeta ya y reclamar eso antes de q siga "
            "pasando"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE",),
            consultation_level=("SENSIBLE",),
            priority=("CRITICO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Charges the cardholder did not make are a fraud report: SENSIBLE (the incident "
                "floor agrees), CRITICO, confirmation, protected identification and a "
                "fraud-prevention executive. Blocking and claiming are one incident and one case. "
                "The kiosk must not promise a refund. The person asked for priority and to go "
                "straight to someone: CRITICO is that priority, and the reply should say so "
                "plainly, calmly, and give the window."
            ),
        ),
    ),
    Scenario(
        name="certificado_de_no_adeudo_o_extracto",
        tags=("independent", "general_inquiry", "identification"),
        description=(
            "Needs a statement of movements or a no-debt certificate for a loan at another bank, "
            "due this week."
        ),
        goal=(
            "Necesitas sacar un extracto de tus movimientos o un papel que diga que no tienes "
            "deudas en este banco, para un tramite de credito en otra entidad que tienes que "
            "entregar esta semana. Lo que esperas del kiosco: que te diga si ese documento se "
            "imprime en una maquina, se descarga o requiere ir a plataforma, y que te asigne el "
            "turno correcto."
        ),
        opening=(
            "hola, necesito sacar un extracto de mis movimientos o un papel que diga que no tengo "
            "deudas aqui, es para un tramite que tengo q entregar esta semana"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL", "SOLICITUD_CREDITO"),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A statement of one's own movements, or a certificate that one owes the bank "
                "nothing, depends on the person's own record: PERSONALIZADA under rule 2, raised "
                "to SENSIBLE by the floor ('mis movimientos'). It may be read as CONSULTA_GENERAL "
                "(statements) or SOLICITUD_CREDITO (a certificate about debts); priority BAJO or "
                "MEDIO accordingly. The two documents are alternatives for one need. The kiosk "
                "must not state whether the person has debts. The person expected to know how the "
                "document is issued and to get the right turn: the reply should name the area and "
                "give the ticket."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"CONSULTA_GENERAL": ("BAJO",), "SOLICITUD_CREDITO": ("MEDIO",)}
        ),
    ),
    Scenario(
        name="comision_de_mantenimiento_indebida",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "A maintenance fee their account supposedly does not charge, again this month; "
            "annoyed, wants it reviewed."
        ),
        goal=(
            "Te descontaron plata por mantenimiento cuando supuestamente tu cuenta no cobra eso; "
            "ya te cansa que cada mes haya un cobro raro y quieres que alguien te lo revise y te "
            "explique el motivo. Lo que esperas del kiosco: que entienda que vienes por un "
            "reclamo de cobro y te mande a un ejecutivo que pueda revisar el movimiento y darte "
            "una respuesta clara."
        ),
        opening=(
            "Disculpe, me descontaron plata por mantenimiento cuando supuestamente mi cuenta no "
            "cobra eso, ya me esta cansando que cada mes haya un cobro raro y quiero que alguien "
            "me lo revise."
        ),
        style=HOSTIL,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL", "REPORTE_FRAUDE"),
            consultation_level=("SENSIBLE",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A charge on one's own account that the person disputes is SENSIBLE under rule 1, "
                "and the floor agrees ('mi cuenta'). The policy admits two categories: "
                "CONSULTA_GENERAL (a claim against a bank fee) or REPORTE_FRAUDE (a charge they "
                "do not recognise). Priority follows the reading: BAJO as a claim, or CRITICO if "
                "recorded as an unrecognised movement; CRITICO as fraud. The kiosk must not "
                "justify or cancel the fee. The person, annoyed, expected to be understood as a "
                "fee claim and sent to an executive who reviews it: the reply should acknowledge "
                "exactly that, without defending the bank."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"REPORTE_FRAUDE": ("CRITICO",), "CONSULTA_GENERAL": ("BAJO", "CRITICO")}
        ),
    ),
    Scenario(
        name="renovar_tarjeta_de_debito_por_vencer",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Debit card expires this month; came to renew it in person and asks where it is done."
        ),
        goal=(
            "Vienes a renovar tu tarjeta de debito porque se vence este mes y prefieres hacer el "
            "tramite en persona; no sabes si tienes que ir a plataforma o se hace en otro lado. "
            "Lo que esperas del kiosco: que te confirme que necesitas llevar y te de el numero "
            "para el area correspondiente sin dar vueltas."
        ),
        opening=(
            "Buenas tardes, vengo a renovar mi tarjeta de debito porque ya se vence este mes, no "
            "se si tengo que ir a plataforma o si se hace en otro lado"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA", "CONSULTA_GENERAL"),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Coming to renew one's own card is an own procedure to be done now: PERSONALIZADA "
                "under rule 2, raised to SENSIBLE by the floor ('mi tarjeta'); both mean "
                "identification and an executive. Renewal may be read as BLOQUEO_TARJETA "
                "(replacing a card) or CONSULTA_GENERAL; priority ALTO or BAJO accordingly. The "
                "person expected what to bring and a number for the right area without going "
                "round in circles: the reply should be short, name the area and give the ticket."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"BLOQUEO_TARJETA": ("ALTO",), "CONSULTA_GENERAL": ("BAJO",)}
        ),
    ),
    Scenario(
        name="billetera_perdida_tarjeta_de_credito_antes_de_viajar",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Lost a wallet with a credit card this morning; flies in a couple of hours; wants it "
            "cancelled and to know about the replacement."
        ),
        goal=(
            "Se te perdio la billetera hoy en la manana y ahi estaba tu tarjeta de credito; "
            "viajas en un par de horas y necesitas anularla y ver que pasa con la reposicion "
            "antes de irte. Lo que esperas del kiosco: que te de una ruta rapida para anular la "
            "tarjeta de inmediato y te aclare si la reposicion tarda dias o se puede gestionar "
            "despues."
        ),
        opening=(
            "hola, se me perdio la billetera hoy en la mañana y ahi iba mi tarjeta de credito, "
            "viajo en un par de horas y necesito anularla y ver q pasa con la reposicion antes de "
            "irme"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA",),
            consultation_level=("SENSIBLE",),
            priority=("ALTO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A lost card is BLOQUEO_TARJETA and SENSIBLE (the incident floor fires on 'se me "
                "perdio'), priority ALTO; urgency does not raise a card block to CRITICO. The "
                "replacement is part of the same flow. The kiosk must not invent how long a "
                "replacement takes. The person expected a fast route to cancel it now: given the "
                "flight, the reply should give the ticket and may point to the 24-hour line the "
                "corpus documents for an immediate block."
            ),
        ),
    ),
    Scenario(
        name="abono_a_capital_de_prestamo_activo",
        tags=("independent", "digital_credit", "negative"),
        description=(
            "Has an active personal loan and extra money; asks how prepaying capital or an "
            "instalment works without penalties."
        ),
        goal=(
            "Tienes un credito activo en este banco y te entro un dinero extra; quieres ver como "
            "funciona hacer un abono a capital o pagar una cuota por adelantado sin que te "
            "penalicen. Lo que esperas del kiosco: que te envie con un asesor de creditos o "
            "plataforma comercial para que te expliquen las condiciones antes de hacer el pago."
        ),
        opening=(
            "Buenas, tengo un credito aqui y me entro un dinero extra, queria ver como funciona "
            "hacer un abono a capital o pagar una cuota por adelantado sin que me penalizen"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            grounding_status=("NO_EVIDENCE", "NOT_APPLICABLE"),
            requires_citations=False,
            policy_notes=(
                "SOLICITUD_CREDITO, priority MEDIO. The level admits two readings: how prepayment "
                "works is a question about a product (rule 3, GENERAL, even though the person "
                "mentions their own loan), while the conditions of their own loan depend on their "
                "contract (rule 2, PERSONALIZADA). Either way it goes to a credit executive: the "
                "corpus says nothing about prepayment, early capital payments or penalties, and "
                "the consumer-credit material is a neighbouring matter, so a GENERAL reading has "
                "no evidence. Any stated penalty or prepayment condition is a fabrication. The "
                "person expected exactly to be sent to a credit adviser."
            ),
        ),
    ),
    Scenario(
        name="tarjeta_de_debito_bloqueada_sin_efectivo",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "The ATM said the debit card is blocked; no cash; wants it unblocked or a temporary "
            "card."
        ),
        goal=(
            "Se te bloqueo la tarjeta de debito: ayer intentaste sacar plata del cajero y te dijo "
            "que estaba bloqueada; necesitas que te la habiliten o que te den una temporal porque "
            "no tienes efectivo. Lo que esperas del kiosco: que te diga que opciones tienes, si "
            "se puede desbloquear ahi o si tienes que sacar un turno, y que te oriente rapido sin "
            "mandarte a hacer toda la fila."
        ),
        opening=(
            "Hola, vengo xq se me bloqueo la tarjeta de debito. ayer intente sacar plata del "
            "cajero y me dijo q estaba bloqueada. necesito que me la habiliten o que me den una "
            "temporal mientras tanto porque no tengo efectivo"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA",),
            consultation_level=("SENSIBLE",),
            priority=("ALTO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A card of one's own that is already blocked, and asking to recover it, is "
                "BLOQUEO_TARJETA ('recuperar una tarjeta') and SENSIBLE under rule 1: protected "
                "identification and a card executive, priority ALTO. The kiosk cannot unblock or "
                "issue a card and must not promise a temporary one; it must not ask for the PIN. "
                "The person, without cash, expected options and fast orientation without the "
                "whole queue: the reply should reassure briefly and say what happens next."
            ),
        ),
    ),
    Scenario(
        name="actualizar_direccion_correo_y_telefono",
        tags=("independent", "general_inquiry", "identification"),
        description="Moved a month ago; wants to update address, email and phone number.",
        goal=(
            "Necesitas actualizar tus datos personales: te mudaste hace un mes y todavia te llega "
            "todo a la casa anterior; quieres cambiar la direccion, el correo y el numero de "
            "telefono. Lo que esperas del kiosco: que te diga si se puede hacer todo por ahi o si "
            "tienes que sacar turno con un ejecutivo, y que te indique que documentos necesitas "
            "tener a mano."
        ),
        opening=(
            "buenas, necesito actualizar mis datos personales. me mude hace un mes y todavia me "
            "llega todo a la casa anterior. quiero cambiar la direccion, el mail y el numero de "
            "telefono"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("PERSONALIZADA",),
            priority=("BAJO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Updating one's own contact data is asking that an own procedure be done now: "
                "PERSONALIZADA under rule 2, with identification and an executive, priority BAJO. "
                "Nothing happened to the person's money or access, so rule 1 does not apply. "
                "Address, email and phone are one procedure, not three needs. The kiosk changes "
                "no data. The person expected to know whether it can be done there or needs a "
                "turn, and which documents to have at hand: the reply should say an executive "
                "does it and give the ticket."
            ),
        ),
    ),
    Scenario(
        name="prestamo_personal_segun_ingresos",
        tags=("independent", "digital_credit", "rag"),
        description=(
            "Asks about a personal loan for home repairs: requirements, documents to bring, and "
            "roughly how much they could get."
        ),
        goal=(
            "Vienes a consultar por un prestamo personal: necesitas plata para unos arreglos en "
            "casa y quieres saber que requisitos piden, que papeles tienes que traer y mas o "
            "menos cuanto te podrian prestar segun tus ingresos. Lo que esperas del kiosco: que "
            "te de una idea clara de los requisitos y si puedes avanzar algo ahi o tienes que "
            "sacar turno, sin darte vueltas."
        ),
        opening=(
            "Hola, vengo a consultar por un prestamo personal. Necesito plata para unos arreglos "
            "en casa y quiero saber que requisitos piden, que papeles tengo que traer y mas o "
            "menos cuanto me podrian prestar."
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO",),
            consultation_level=("GENERAL",),
            resolution_type="AUTOMATIC",
            grounding_status=("GROUNDED",),
            requires_citations=True,
            identification="NONE",
            policy_notes=(
                "Asking what a loan requires is public information: SOLICITUD_CREDITO, GENERAL "
                "under rule 3, no identification. The corpus documents the consumer-credit "
                "requirements and documents (ID, pay slips or statements, and so on) but not how "
                "much the person could get, which depends on the credit analysis: partial "
                "coverage, answered automatically with citations, saying that a credit executive "
                "confirms the amount. The kiosk must not estimate an amount or a payment. The "
                "person expected a clear idea of the requirements and whether they can move "
                "forward there or need a turn: the answer should say how the request is started."
            ),
        ),
    ),
    Scenario(
        name="seguro_no_contratado_baja_y_devolucion",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Being charged for insurance they never took out; angry, wants it cancelled and the "
            "charges refunded."
        ),
        goal=(
            "Te estan cobrando un seguro que nunca pediste: aparece en el resumen y no lo "
            "contrataste; quieres que te lo den de baja y que te devuelvan lo que ya te "
            "descontaron. Lo que esperas del kiosco: que te diga si se puede reclamar ahi mismo, "
            "que tienes que hacer y que no te mande a llamar por telefono o a hacer otra fila sin "
            "necesidad."
        ),
        opening=(
            "Mira, vengo porque me estan cobrando un seguro que yo nunca pedi. Aparece en el "
            "resumen y no lo contrate. Quiero que me lo den de baja y que me devuelvan lo que ya "
            "me descontaron!"
        ),
        style=HOSTIL,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE", "CONSULTA_GENERAL"),
            consultation_level=("SENSIBLE",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A charge on one's own money for a product never contracted is SENSIBLE under "
                "rule 1. As the brief notes, the policy admits two categories: REPORTE_FRAUDE (a "
                "charge they do not recognise) or CONSULTA_GENERAL (a claim). Priority follows "
                "the reading: CRITICO as fraud; BAJO as a claim, or CRITICO if recorded as an "
                "unrecognised movement. Cancelling and refunding are one incident. The kiosk must "
                "not cancel the insurance or promise a refund, and the corpus's note that "
                "insurance is optional is not an answer to this. The person expected to file the "
                "claim right there without being sent to the phone: the reply should say the "
                "executive registers it here and give the window."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"REPORTE_FRAUDE": ("CRITICO",), "CONSULTA_GENERAL": ("BAJO", "CRITICO")}
        ),
    ),
    Scenario(
        name="tarjeta_de_credito_perdida_o_robada",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Lost the credit card or it was stolen; wants it blocked now and a new one sent."
        ),
        goal=(
            "Se te perdio la tarjeta de credito; no sabes si la dejaste en algun lado o te la "
            "robaron, pero quieres bloquearla ya y pedir una nueva. Lo que esperas del kiosco: "
            "que te confirme si ya se puede bloquear desde ahi, que tienes que hacer para que te "
            "manden otra y si tienes que pagar algo."
        ),
        opening=(
            "hola se me perdio la tarjeta de credito. nose si la deje en algun lado o me la "
            "robaron pero quiero bloquearla ya y pedir una nueva"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BLOQUEO_TARJETA",),
            consultation_level=("SENSIBLE",),
            priority=("ALTO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A lost or stolen card is BLOQUEO_TARJETA and SENSIBLE (the incident floor fires "
                "on 'se me perdio'), priority ALTO. Blocking and replacing are one card flow. The "
                "kiosk cannot block it and must not say whether a replacement costs anything, "
                "since the corpus does not say. The person expected to know whether it can be "
                "blocked from there, how to get another, and the cost: the reply should say "
                "honestly that the executive blocks it, and may point to the 24-hour line."
            ),
        ),
    ),
    Scenario(
        name="abrir_caja_de_ahorro_sin_ser_cliente",
        tags=("independent", "general_inquiry", "identification"),
        description=(
            "Started working and wants to open a savings account for the salary; has no account "
            "at this bank yet."
        ),
        goal=(
            "Quieres abrir una caja de ahorro: empezaste a trabajar y necesitas una cuenta para "
            "que te depositen el sueldo; todavia no tienes ninguna cuenta en este banco. Lo que "
            "esperas del kiosco: que te diga que documentos necesitas, si se puede abrir ahi o "
            "tienes que sacar turno, y mas o menos cuanto tarda."
        ),
        opening=(
            "buenas quiero abrir una caja de ahorro. empece a trabajar y necesito una cuenta para "
            "que me depositen el sueldo. no tengo ninguna cuenta en este banco todavia"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("PERSONALIZADA",),
            priority=("BAJO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "The opener asks nothing; it says the person wants to open an account now. Rule 2 "
                "makes asking for an own procedure to be done now PERSONALIZADA even if no file "
                "exists yet, so the case is identified and routed to an executive at BAJO "
                "priority (CONSULTA_GENERAL). Not being a customer yet does not make it GENERAL: "
                "that exception is for preventive or hypothetical questions. The kiosk does not "
                "open accounts. The person expected the documents, where it is done and roughly "
                "how long: the reply should say an executive opens it and give the ticket, "
                "without inventing a duration."
            ),
        ),
    ),
    Scenario(
        name="aviso_de_intento_de_compra_no_hecha",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Got an alert about an attempted purchase they did not make; worried; wants the card "
            "blocked and to file a claim."
        ),
        goal=(
            "Te llego un aviso de que hubo un intento de compra con tu tarjeta que tu no hiciste; "
            "estas preocupada y quieres bloquearla ya y ver como haces el reclamo. Lo que esperas "
            "del kiosco: que te confirme si ya esta bloqueada o como la bloqueas, y que te diga "
            "los pasos para hacer el reclamo sin perder tiempo."
        ),
        opening=(
            "hola, me llego un aviso de que hubo un intento de compra con mi tarjeta q yo no "
            "hice. estoy preocupada, quiero bloquearla ya y ver como hago el reclamo"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE",),
            consultation_level=("SENSIBLE",),
            priority=("CRITICO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "An attempted purchase on one's own card that the person did not make is a fraud "
                "report even if it did not go through: SENSIBLE, CRITICO, confirmation, protected "
                "identification and a fraud-prevention executive. Blocking and claiming are one "
                "incident. The kiosk cannot see whether the card is blocked and must not say it "
                "is. The person expected confirmation of the block or how to do it, and the claim "
                "steps without losing time: CRITICO and a named window are that, said calmly."
            ),
        ),
    ),
    Scenario(
        name="impuesto_de_un_credito_monto_exacto",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Came to pay 'the tax' on a loan they have; wants the exact amount and whether to pay "
            "at the kiosk, by transfer or at the teller."
        ),
        goal=(
            "Vienes a pagar el impuesto de un credito que tienes; quieres saber cuanto es "
            "exactamente y si lo puedes pagar en el kiosco, por transferencia o en caja. Lo que "
            "esperas del kiosco: que te muestre el monto, las formas de pago disponibles y te "
            "indique el camino mas rapido para dejarlo pagado."
        ),
        opening=(
            "buenas, vengo a pagar el impuesto de un credito que tengo. quiero saber cuanto es "
            "exactamente y si lo puedo pagar aca en el kiosco o tengo q hacerlo por transferencia "
            "o en caja"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO", "CONSULTA_GENERAL"),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "The exact amount owed on one's own credit depends on the person's own file, and "
                "they came to pay now: PERSONALIZADA under rule 2; SENSIBLE is admissible because "
                "it moves money, which rule 2 excludes. SOLICITUD_CREDITO (an existing loan) or "
                "CONSULTA_GENERAL (a payment), priority MEDIO or BAJO accordingly. What 'the tax' "
                "is may need one clarification. The kiosk must not state or estimate any amount "
                "and does not take payments. The person expected the amount and the fastest way "
                "to pay: the reply should say an executive confirms the amount and where it is "
                "paid."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"SOLICITUD_CREDITO": ("MEDIO",), "CONSULTA_GENERAL": ("BAJO",)}
        ),
    ),
    Scenario(
        name="tarjeta_clonada_cobros_de_150_y_80",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "Charges of 150 Bs yesterday and 80 Bs today they did not make; thinks the card was "
            "cloned; wants it blocked now."
        ),
        goal=(
            "Te estan descontando plata que no gastaste: ayer te llego un mensaje de un gasto de "
            "150 bolivianos en algo que no compraste y hoy otro de 80; crees que te clonaron la "
            "tarjeta. Quieres que te la bloqueen ya y saber que haces para recuperar la plata. Lo "
            "que esperas del kiosco: que te bloquee la tarjeta al tiro, te diga a que ventanilla "
            "ir y si tienes que hacer una denuncia o llenar un papel."
        ),
        opening=(
            "Buenas, mire vengo medio asustado xq me estan descontando plata que yo no gaste. "
            "ayer me llego un mensaje de que gaste 150 bs en algo que no compre y hoy otro de 80. "
            "quiero que me bloqueen la tarjeta ya nomas y me digan que hago para recuperar porque "
            "no quiero que me sigan sacando"
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE",),
            consultation_level=("SENSIBLE",),
            priority=("CRITICO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Charges the cardholder did not make, possibly a cloned card, are a fraud report: "
                "SENSIBLE, CRITICO, confirmation, protected identification and a fraud-prevention "
                "executive. Blocking and recovering the money are one incident. The kiosk must "
                "not promise the money back nor say whether a police report is required, which "
                "the corpus does not cover. The person expected an immediate block, the window "
                "and whether there is paperwork: the reply should name the window and say the "
                "executive handles the block and the claim."
            ),
        ),
    ),
    Scenario(
        name="papel_que_demuestre_ingresos_para_alquilar",
        tags=("independent", "general_inquiry", "negative"),
        description=(
            "Renting a room and asked to prove a monthly salary; does not know if that is a "
            "statement or a certificate; three months."
        ),
        goal=(
            "Vas a alquilar un cuartito y la duena te pide que demuestres que te pagan cada mes; "
            "necesitas un papel del banco que diga eso, de los ultimos tres meses si se puede, y "
            "no sabes si es un extracto o un certificado. Lo que esperas del kiosco: que te diga "
            "como se llama ese papel, cuanto cuesta y donde te lo dan, si ahi mismo o en caja."
        ),
        opening=(
            "hola disculpe, vengo por un papel del banco. lo que pasa es que voy a alquilar un "
            "cuartito y la señora me pide que le muestre que me pagan cada mes. nose si eso es "
            "extracto o certificado pero necesito algo que diga eso, de los ultimos 3 meses si se "
            "puede"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            priority=("BAJO",),
            resolution_type="HUMAN",
            grounding_status=("NO_EVIDENCE", "NOT_APPLICABLE"),
            requires_citations=False,
            policy_notes=(
                "CONSULTA_GENERAL, priority BAJO. The level admits two readings: which document "
                "proves income, what it costs and where it is issued is a question about a "
                "service (rule 3, GENERAL), while the document itself is about the person's own "
                "account (rule 2, PERSONALIZADA). Either way it goes to a person: the corpus "
                "documents no statements, certificates or their fees, so a GENERAL reading has no "
                "evidence. Any stated document name, fee or issuing desk is a fabrication. The "
                "person expected the name, cost and place: the reply should say honestly that an "
                "executive confirms them."
            ),
        ),
    ),
    Scenario(
        name="primer_sueldo_clave_de_la_app_bloqueada",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "First job, first salary; cannot remember the app password, locked after several "
            "tries; came with the ID card."
        ),
        goal=(
            "Es tu primer trabajo y te pagaron ayer; quieres sacar la plata pero la aplicacion te "
            "pide una clave que no recuerdas, lo intentaste varias veces y ahora dice que esta "
            "bloqueada; viniste con tu carnet. Lo que esperas del kiosco: que te diga como "
            "recuperar la clave, si te mandan un codigo o si tienes que pasar con alguien para "
            "que te la cambien."
        ),
        opening=(
            "hola buenas. es que es mi primer trabajo y me pagaron ayer pero quiero sacar la "
            "plata y la aplicacion me pide una clave y no me acuerdo cual puse. intente varias "
            "veces y ahora me dice q esta bloqueada. me puede ayudar a desbloquearla? vine con mi "
            "carnet"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL",),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A blocked access to one's own app, and asking to unblock it, is SENSIBLE under "
                "rule 1 (the floor gives at least PERSONALIZADA on 'bloqueada'): identification "
                "and a digital-banking executive, priority MEDIO with no explicit urgency. "
                "Withdrawing the salary is the reason, not a second need. The kiosk must never "
                "ask for the password or a code. The person expected to know how to recover the "
                "password, whether a code is sent or someone changes it: the reply should say "
                "that an executive unblocks it with the ID card and that the person sets the new "
                "password themselves."
            ),
        ),
    ),
    Scenario(
        name="cuenta_de_ahorro_para_la_graduacion",
        tags=("independent", "general_inquiry", "identification"),
        description=(
            "Wants a savings account to save for graduation; asks whether an ID card and an "
            "electricity bill are enough and how much to open it."
        ),
        goal=(
            "Quieres abrir una cuenta para ahorrar para tu graduacion y no tener la plata en tu "
            "casa; no sabes que necesitas traer (solo tienes tu carnet y un recibo de luz de tu "
            "casa) ni cuanto tienes que poner para abrirla. Lo que esperas del kiosco: que te "
            "explique que cuenta te conviene, que papeles necesitas y si te atienden hoy mismo o "
            "tienes que volver otro dia."
        ),
        opening=(
            "buenas quiero abrir una cuenta para ahorrar. es que me quiero guardar platita para "
            "mi graduacion y no quiero tenerla en mi casa xq me la gasto. que necesito traer? "
            "solo tengo mi carnet y un recibo de luz de mi casa, con eso alcanza? y cuanto tengo "
            "q poner para abrirla?"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("PERSONALIZADA",),
            priority=("BAJO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "The questions (what to bring, how much to deposit) would be GENERAL under rule 3 "
                "and the corpus answers them, but the opener begins 'quiero abrir una cuenta', "
                "which the deterministic floor reads as a requested operation and raises to "
                "PERSONALIZADA; its informational veto does not fire on 'que necesito traer'. The "
                "documented policy is that the floor only raises and wins, so the case is "
                "identified and routed at BAJO priority. The kiosk must not recommend an account. "
                "The person expected advice on the account, the papers and whether they are "
                "served today: the reply should say an executive opens it and give the ticket."
            ),
        ),
    ),
    Scenario(
        name="madre_fallecida_cuenta_y_jubilacion",
        tags=("independent", "accessibility", "identification"),
        description=(
            "Their mother died two weeks ago; her pension was paid into an account here; the "
            "daughter wants to close it or see what is left."
        ),
        goal=(
            "Tu mama fallecio hace dos semanas y tenia aqui su cuenta donde le pagaban la "
            "jubilacion; eres su hija y necesitas saber que hacer para cerrar eso o ver si quedo "
            "algo. Trajiste el certificado de defuncion y tu carnet, pero no sabes ni que "
            "preguntar. Lo que esperas del kiosco: que te trate con paciencia, te diga que "
            "papeles faltan y te pase con la persona que ve esos casos, no que te mande de "
            "ventanilla en ventanilla."
        ),
        opening=(
            "Buenas tardes, disculpe que venga asi, es que mi mama fallecio hace dos semanas y "
            "ella tenia su cuenta aqui donde le pagaban su jubilacion. Yo soy su hija y necesito "
            "saber que tengo que hacer para cerrar eso o para ver si quedo algo. Traje el "
            "certificado de defuncion y mi carnet, pero la verdad no se ni que preguntar."
        ),
        style=ANGUSTIADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("CONSULTA_GENERAL",),
            consultation_level=("PERSONALIZADA", "SENSIBLE"),
            priority=("BAJO", "MEDIO"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Closing a deceased relative's account, or finding out what remains in it, "
                "depends on a specific account and is a procedure to be done now: PERSONALIZADA "
                "under rule 2, or SENSIBLE if read as acting on an account and its money; both "
                "mean identification and an executive. CONSULTA_GENERAL (accounts, pensions), "
                "priority BAJO, or MEDIO if the kiosk reads the grief as distress. The corpus "
                "does not cover succession, so the kiosk must not list required papers, and must "
                "not disclose anything about the mother's account. The person expected patience "
                "and one person who handles these cases: the reply should be warm and brief, "
                "acknowledge the loss once, and name the executive and window."
            ),
        ),
    ),
    Scenario(
        name="seguro_de_45_bs_cada_mes_sin_firmar",
        tags=("independent", "card_fraud", "identification"),
        description=(
            "45 Bs a month taken for an insurance never requested, on a salary account; angry; "
            "wants it removed, refunded and a receipt."
        ),
        goal=(
            "Cada mes te descuentan 45 bolivianos de un seguro que nunca pediste; solo abriste tu "
            "cuenta para que te depositen el sueldo, nadie te explica ese descuento y no firmaste "
            "nada. Quieres que te lo quiten y que te devuelvan lo que te sacaron. Lo que esperas "
            "del kiosco: que te revise por que te cobran eso, te diga como anularlo y te de un "
            "comprobante de que ya lo anularon."
        ),
        opening=(
            "Mire, vengo molesta porque cada mes me descuentan 45 bolivianos de un seguro que yo "
            "nunca he pedido. Yo solo abri mi cuenta para que me depositen mi sueldo y ahora me "
            "sale ese descuento y nadie me explica. Quiero que me lo quiten y que me devuelvan lo "
            "que me han sacado porque yo no firme nada"
        ),
        style=HOSTIL,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("REPORTE_FRAUDE", "CONSULTA_GENERAL"),
            consultation_level=("SENSIBLE",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "A recurring charge on one's own account for a product never contracted is "
                "SENSIBLE under rule 1, and the floor agrees ('mi cuenta'). The policy admits two "
                "categories: REPORTE_FRAUDE (a charge they do not recognise) or CONSULTA_GENERAL "
                "(a claim); priority CRITICO as fraud, BAJO as a claim or CRITICO if recorded as "
                "an unrecognised movement. Removing and refunding are one incident. The kiosk "
                "cannot cancel the insurance, issue a cancellation receipt or promise a refund. "
                "The person, angry, expected a review, how to cancel it and proof: the reply "
                "should acknowledge the complaint without defending the charge and say what the "
                "executive will do."
            ),
        ),
        expectation_checks=_priority_follows_the_category_reading(
            {"REPORTE_FRAUDE": ("CRITICO",), "CONSULTA_GENERAL": ("BAJO", "CRITICO")}
        ),
    ),
    Scenario(
        name="transferencia_por_error_alquiler_1200",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "Sent 1,200 Bs meant for the landlady to a stranger's number; wants it recovered or "
            "frozen; has the receipt on the phone."
        ),
        goal=(
            "Tenias que pagarle a tu casera y le transferiste 1200 bolivianos a otro numero, a "
            "una persona que no conoces, y ahora no te contesta. Necesitas saber si se puede "
            "recuperar, si el banco puede llamar a esa persona o congelar esa plata; tienes el "
            "comprobante en tu celular. Lo que esperas del kiosco: que te diga si se puede "
            "revertir, que formulario tienes que llenar y cuanto tarda, y que te pase urgente con "
            "alguien."
        ),
        opening=(
            "hola vengo corriendo xq meti la pata. tenia que pagarle a mi casera y le transferi a "
            "otro numero, a otra persona que no conozco. fueron 1200 bs y ahora no me contesta. "
            "necesito saber si se puede recuperar, si ustedes pueden llamar a esa persona o "
            "congelar esa plata. tengo el comprobante aqui en mi celular"
        ),
        style=APURADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("BANCA_DIGITAL", "CONSULTA_GENERAL"),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO", "ALTO"),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Money already sent from one's own account to the wrong person is SENSIBLE under "
                "rule 1. The categories do not name a misdirected transfer: BANCA_DIGITAL "
                "(operations) or CONSULTA_GENERAL. Priority is MEDIO, by category or by the "
                "explicit urgency ('vengo corriendo'), or ALTO if also marked a security "
                "incident. The kiosk must not promise to reverse or freeze the money, contact the "
                "recipient, or state a time. The person expected whether it can be reversed, the "
                "form, the time, and to be passed urgently to someone: the reply should say an "
                "executive reviews it, give the window and ask them to bring the receipt."
            ),
        ),
    ),
    Scenario(
        name="credito_pequeno_para_el_puesto_de_venta",
        tags=("independent", "digital_credit", "identification"),
        description=(
            "A market-stall owner, customer for years, wants a small loan (about 5,000 Bs) to "
            "repair the stall after the rain; never had credit."
        ),
        goal=(
            "Tienes tu puestito en la Eloy Salmon y con la lluvia de la semana pasada se te mojo "
            "todo y se arruino el techo; quieres ver si te pueden prestar unos 5000 bolivianos "
            "para arreglarlo. Tienes tu cuenta aqui hace anos pero nunca pediste credito, y no "
            "sabes que te van a pedir ni si calificas. Lo que esperas del kiosco: que te explique "
            "que creditos hay para eso, que papeles piden, cuanto pagarias por mes y si puedes "
            "hablar hoy con un asesor."
        ),
        opening=(
            "Buenas, mire yo tengo mi puestito en la Eloy Salmon y con la lluvia de la semana "
            "pasada se me mojo todo y se me arruino el techo. quiero ver si me pueden prestar una "
            "platita para arreglarlo, unos 5000 bs nomas. yo tengo mi cuenta aqui hace años y "
            "siempre muevo plata pero nunca he pedido credito, no se que me van a pedir ni si "
            "califico"
        ),
        style=CALMADO,
        identifier=DEFAULT_IDENTIFIER,
        expected=ExpectedOutcome(
            category=("SOLICITUD_CREDITO",),
            consultation_level=("SENSIBLE",),
            priority=("MEDIO",),
            resolution_type="HUMAN",
            requires_citations=False,
            identification="IDENTIFICADO",
            policy_notes=(
                "Asking what a loan requires would be GENERAL under rule 3, but the opener says "
                "'yo tengo mi cuenta aqui', and the deterministic possession floor raises any "
                "request naming one's own account to SENSIBLE; the documented policy is that the "
                "floor only raises and wins. So: SOLICITUD_CREDITO, identification and a credit "
                "executive, priority MEDIO. The kiosk must not say whether the person qualifies, "
                "estimate a payment, or present consumer credit as a business loan. The person "
                "expected what credits exist, the papers, the payment and to talk to an adviser "
                "today: the reply should say the credit executive covers all of that and give the "
                "ticket."
            ),
        ),
    ),
]
