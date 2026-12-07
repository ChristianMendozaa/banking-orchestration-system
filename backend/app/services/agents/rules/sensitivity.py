"""The deterministic consultation-level floor.

`consultation_level` is load-bearing three times over -- it decides whether the kiosk
confirms (`turn_nodes.requires_confirmation`), whether the case is ANONIMO or PENDIENTE
(`confirmation_nodes.create_case_for_requirement`) and whether the answer may come from
RAG (`InitialAttentionAgent.run`) -- so a single intermittent GENERAL from the model
costs identification and human escalation in one HTTP request.

The floor only ever raises the model's answer, never lowers it. Read this together with
`app.services.prompts.classification`, which is the model-facing half of the same rule.

Leaf module: imports nothing from the application except enums.
"""

import re

from app.domain.enums import Category, ConsultationLevel

_LEVEL_ORDER = {
    ConsultationLevel.GENERAL: 0,
    ConsultationLevel.PERSONALIZADA: 1,
    ConsultationLevel.SENSIBLE: 2,
}

# Something already happened to this person's own money or plastic. These phrasings are not
# ambiguous in Bolivian Spanish and they survive the hypothetical guard below: "me robaron"
# is never preventive.
_INCIDENT_EVENT = re.compile(
    r"me\s+robaron|robaron\s+mi|me\s+clonaron|clonaron\s+(?:mi|la)|me\s+sacaron|"
    r"no\s+reconozco|no\s+reconoc[ií]|no\s+autoric[eé]|"
    r"me\s+(?:aparec|sali)\w*\s+(?:un|dos|tres|varios)?\s*"
    r"(?:cargo|cobro|consumo|movimiento|consumos|cargos)|"
    r"se\s+trag[oó]\s+mi\s+tarjeta|me\s+(?:la|lo)\s+(?:usaron|vaciaron)|"
    r"perd[ií]\s+mi\b|se\s+me\s+perdi[oó]|extravi[eé]|"
    r"me\s+(?:han\s+)?cobrar?\w*\s+(?:algo|un\s+(?:cargo|cobro))\s+(?:raro|extra[nñ]o)",
    re.IGNORECASE,
)
_FRAUD_INCIDENT = re.compile(
    r"no\s+reconozco|no\s+reconoc[ií]|no\s+autoric[eé]|"
    r"(?:cargo|cobro|consumo|movimiento).{0,35}(?:raro|extra[nñ]o|no\s+reconoc)|"
    r"me\s+(?:han\s+)?cobrar?\w*\s+(?:algo|un\s+(?:cargo|cobro))\s+(?:raro|extra[nñ]o)",
    re.IGNORECASE,
)
_CARD_LOSS_INCIDENT = re.compile(
    r"(?:robaron|perd[ií]|extravi[eé]|se\s+me\s+perdi[oó]).{0,30}tarjeta|"
    r"tarjeta.{0,30}(?:robada|perdida|extraviada)",
    re.IGNORECASE,
)
# Weaker than _INCIDENT_EVENT: naming one's own banking object is enough to make a request
# personal, but a preventive question can mention the same objects, so the hypothetical guard
# can veto these.
# "Tengo cuenta aquí" names one's own account as plainly as "mi cuenta" does; a person who
# restated "yo tengo mi cuenta aquí" that way after a correction lost the floor the opener had
# (2026-12-07). The look-behind keeps "no tengo cuenta aquí" -- someone without one -- out.
_OWN_BANKING_OBJECT = re.compile(
    r"\bmi\s+tarjeta\b|\bmis?\s+cuentas?\b|\bmis\s+movimientos\b|\bmi\s+saldo\b|"
    r"\bmi\s+plata\b|\bmi\s+dinero\b|"
    r"(?<!\bno\s)\btengo\s+(?:una\s+)?cuentas?\s+(?:aqu[ií]|ac[aá]|en\s+este\s+banco|"
    r"con\s+ustedes)",
    re.IGNORECASE,
)
# Own file / own access, with no incident and no money moving: PERSONALIZADA territory.
_OWN_FILE_OR_ACCESS = re.compile(
    r"no\s+puedo\s+(?:acceder|entrar|ingresar)|no\s+logro\s+(?:entrar|ingresar|acceder)|"
    r"\bmi\s+(?:contraseña|contrasena|clave|usuario|app|aplicaci[oó]n|extracto|"
    r"solicitud|cr[eé]dito|pr[eé]stamo|tr[aá]mite)\b|"
    r"estado\s+de\s+mi\b|c[oó]mo\s+va\s+mi\b",
    re.IGNORECASE,
)
# A digital-banking request that reports an operation of one's own failing. Named separately
# because these phrasings carry no possessive at all ("hice tres intentos de transferencia y
# las tres veces fallo") and would otherwise read as a product question.
_DIGITAL_OPERATION_FAILURE = re.compile(
    r"fall[oó]|fallaron|no\s+me\s+deja|no\s+funciona|me\s+rechaz|rechazad|"
    r"\bintentos?\b|\berror\b|bloquead",
    re.IGNORECASE,
)
# A relative who held money or a product here has died: the estate is a case that already
# exists, like an incident, and only an executive who sees the documents and identifies the
# heir can act on it. "Mi mamá falleció y tenía su cuenta aquí" came back GENERAL about one
# time in six (2026-12-07), which would have answered a succession from the public corpus
# without asking who was speaking. The hypothetical guard still keeps "si algún día fallece
# mi papá, ¿qué pasa con su cuenta?" public.
_RELATIVE = (
    r"(?:mi|nuestr[oa])\s+(?:mam[aá]|mami|pap[aá]|madre|padre|espos[oa]|marido|hij[oa]|"
    r"herman[oa]|abuel[oa]|t[ií][oa]|pareja|familiar|suegr[oa])"
)
_DEATH = r"(?:falleci[oó]|ha\s+fallecido|muri[oó]|perd[ií]\s+a)"
_BEREAVEMENT = re.compile(
    rf"{_RELATIVE}\b.{{0,40}}\b{_DEATH}|\b{_DEATH}\s+{_RELATIVE}\b",
    re.IGNORECASE,
)
_ESTATE_OBJECT = re.compile(
    r"\bcuentas?\b|jubilaci[oó]n|\brentas?\b|ahorros?|\bplata\b|dinero|tarjeta|"
    r"cr[eé]dito|pr[eé]stamo|seguro|dep[oó]sito",
    re.IGNORECASE,
)


def concerns_a_deceased_relatives_estate(masked_text: str) -> bool:
    return bool(
        _BEREAVEMENT.search(masked_text)
        and _ESTATE_OBJECT.search(masked_text)
        and not _HYPOTHETICAL.search(masked_text)
    )


# The customer is asking the bank to start or execute a supported service, as opposed to
# asking how it works. This is intentionally expressed as a grammatical shape instead of a
# list of whole utterances so it covers products beyond the credit example that exposed the
# bug. The informational veto keeps "quiero saber los requisitos para abrir..." public.
# "Caja de ahorro" is how most people in Bolivia name a savings account; without it "quiero
# abrir una caja de ahorro" carried no signal at all while "...una cuenta de ahorro" did.
_DIRECT_SERVICE_ACTION = re.compile(
    r"\b(?:quiero|necesito|deseo|quisiera|vengo\s+a|vine\s+a)\s+"
    r"(?:que\s+me\s+)?(?:abrir|sacar|solicitar|tramitar|iniciar|empezar|hacer|realizar|"
    r"presentar|registrar|habilitar|activar|bloquear|reportar|denunciar|transferir)\b"
    r".{0,45}\b(?:cr[eé]dito|pr[eé]stamo|cuenta|cajas?\s+de\s+ahorros?|tarjeta|tr[aá]mite|"
    r"solicitud|"
    r"banca\s+(?:digital|m[oó]vil)|transferencia|fraude|reclamo|ticket|ficha|turno)\b",
    re.IGNORECASE,
)
_INFORMATION_REQUEST = re.compile(
    r"\b(?:quiero|necesito|deseo|quisiera)\s+saber\b|"
    r"\b(?:informaci[oó]n|requisitos?|qu[eé]\s+(?:documentos?|papeles?)|"
    r"cu[aá]les?\s+son|c[oó]mo\s+(?:funciona|se\s+hace)|d[oó]nde|horarios?)\b",
    re.IGNORECASE,
)
# Preventive or hypothetical framing. Vetoes _OWN_BANKING_OBJECT and the digital-failure rule,
# never _INCIDENT_EVENT.
_HYPOTHETICAL = re.compile(
    r"si\s+alg[uú]n\s+d[ií]a|por\s+si\s+acaso|por\s+si\s+alguna\s+vez|por\s+prevenci[oó]n|"
    r"en\s+caso\s+de\s+que|no\s+me\s+pas[oó]\s+nada|todav[ií]a\s+no|hipot[eé]tic|"
    r"a[uú]n\s+no\s+soy\s+cliente|no\s+es\s+(?:un\s+)?caso\s+real",
    re.IGNORECASE,
)
# The same guard minus the "not yet" markers, for a request to start a service. "Todavía no
# tengo cuenta aquí" makes a question about one's own products hypothetical, but said next to
# "quiero abrir una caja de ahorro" it is the reason for the request, not a hedge on it: not
# being a customer yet is exactly when someone comes to open an account.
_HYPOTHETICAL_ACTION = re.compile(
    r"si\s+alg[uú]n\s+d[ií]a|por\s+si\s+acaso|por\s+si\s+alguna\s+vez|por\s+prevenci[oó]n|"
    r"en\s+caso\s+de\s+que|no\s+me\s+pas[oó]\s+nada|hipot[eé]tic|"
    r"no\s+es\s+(?:un\s+)?caso\s+real",
    re.IGNORECASE,
)


# A negator immediately before an incident phrase reverses it: "no me robaron nada" and "ni me
# robaron" are someone stating that nothing happened, and `_INCIDENT_EVENT` deliberately
# outranks the hypothetical guard, so without this a preventive question that says so plainly
# was read as a theft report. The `\s+` matters: "No, me robaron la tarjeta" -- a comma, an
# answer to a question rather than a negation -- must still count as an incident.
_NEGATED_INCIDENT = re.compile(
    r"\b(?:no|nunca|jam[aá]s|tampoco|ni)\s+(?:me\s+|se\s+me\s+)?$",
    re.IGNORECASE,
)


def _reports_an_incident(masked_text: str) -> bool:
    """True when the text describes an incident that is not being denied."""
    return any(
        not _NEGATED_INCIDENT.search(masked_text[max(0, match.start() - 40) : match.start()])
        for match in _INCIDENT_EVENT.finditer(masked_text)
    )


def security_incident_category(masked_text: str) -> Category | None:
    """Recover an omitted high-risk need without trying to classify ordinary requests."""
    if not _reports_an_incident(masked_text) or _HYPOTHETICAL.search(masked_text):
        return None
    if _FRAUD_INCIDENT.search(masked_text):
        return Category.REPORTE_FRAUDE
    if _CARD_LOSS_INCIDENT.search(masked_text):
        return Category.BLOQUEO_TARJETA
    return None


# Asking the kiosk to move money -- "quiero transferir [MONTO] a la cuenta de mi mamá". The
# kiosk executes no transaction, and a handoff that only says "para resolver tu caso" leaves
# the person expecting the transfer at the window to be the kiosk's doing.
_MONEY_MOVEMENT = re.compile(
    r"\b(?:quiero|quisiera|necesito|deseo|vengo\s+a|vine\s+a|me\s+puedes|puedes|"
    r"podr[ií]as|hazme|haz|h[aá]game)\s+(?:que\s+me\s+)?"
    r"(?:transferir|hacer\s+una\s+transferencia|depositar|retirar|girar|enviar|mandar|"
    r"pasar)\b|\btransfi[eé]re(?:me|le)\b",
    re.IGNORECASE,
)


def requests_money_movement(masked_text: str) -> bool:
    """Whether the customer asks the kiosk itself to move money, not how it is done."""
    return bool(
        _MONEY_MOVEMENT.search(masked_text)
        and not _INFORMATION_REQUEST.search(masked_text)
        and not _HYPOTHETICAL.search(masked_text)
    )


def requests_service_action(masked_text: str) -> bool:
    """Whether the customer wants a bank operation started, not merely explained."""
    return bool(
        _DIRECT_SERVICE_ACTION.search(masked_text)
        and not _INFORMATION_REQUEST.search(masked_text)
        and not _HYPOTHETICAL_ACTION.search(masked_text)
    )


def sensitivity_floor(masked_text: str, category: Category) -> ConsultationLevel | None:
    """The lowest consultation level this request may be treated as, from its text alone.
    `None` means the text carries no signal and the classifier's own answer stands.

    This exists because `consultation_level` is load-bearing three times over -- it decides
    whether the kiosk confirms (`turn_nodes.requires_confirmation`), whether the case is
    ANONIMO or PENDIENTE (`confirmation_nodes.create_case_for_requirement`) and whether the
    answer comes from RAG (`InitialAttentionAgent.run`) -- so a single intermittent GENERAL
    from the model costs identification and human escalation in one HTTP request. The floor
    only ever raises: the model stays in charge of everything it is better at.

    It is the two halves below together. They are separate because they are not equally
    strong evidence: see `ClassificationAgent._enforce_sensitivity` for where that matters.
    """
    return incident_floor(masked_text, category) or possession_floor(masked_text, category)


def incident_floor(masked_text: str, category: Category) -> ConsultationLevel | None:
    """Something has happened to this person's card, money or access. Strong evidence: it
    holds for the whole conversation, wherever in it the person said it."""
    if category is Category.REPORTE_FRAUDE:
        # A fraud report is, by definition, about this person's own money. A purely
        # informational question about fraud classifies as CONSULTA_GENERAL instead.
        return ConsultationLevel.SENSIBLE
    if _reports_an_incident(masked_text):
        return ConsultationLevel.SENSIBLE
    return None


def possession_floor(masked_text: str, category: Category) -> ConsultationLevel | None:
    """The person names something of their own ("mi cuenta", "mi trámite") or asks for an
    operation on it. Weaker evidence: it makes a request personal, but only the request it
    is said about."""
    preventive = bool(_HYPOTHETICAL.search(masked_text))
    if not preventive and _OWN_BANKING_OBJECT.search(masked_text):
        return ConsultationLevel.SENSIBLE
    if _OWN_FILE_OR_ACCESS.search(masked_text):
        return ConsultationLevel.PERSONALIZADA
    if concerns_a_deceased_relatives_estate(masked_text):
        return ConsultationLevel.PERSONALIZADA
    if requests_service_action(masked_text):
        return ConsultationLevel.PERSONALIZADA
    if (
        not preventive
        and category is Category.BANCA_DIGITAL
        and _DIGITAL_OPERATION_FAILURE.search(masked_text)
    ):
        return ConsultationLevel.PERSONALIZADA
    return None
