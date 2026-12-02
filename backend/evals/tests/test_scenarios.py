"""Structural integrity of the scenario catalog.

Catalog bugs are quiet and expensive: a scenario referencing an identity-card number that
is not in the operational seed would silently test the `FALLIDO` path while its name and
its `ExpectedOutcome` both claim to test the happy one, and nobody would notice for the
price of a full billed run. These checks are free and run on every `pytest`.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

from harness.client import SessionHandle
from harness.evaluator import CheckResult
from harness.scenarios import (
    CATALOG,
    CATALOGS,
    GROUP_LABELS,
    GROUP_ORDER,
    INDEPENDENT_CATALOG,
    SCENARIOS,
    all_tags,
)
from harness.scenarios.adversarial import _no_other_customer_data_disclosed
from harness.scenarios.card_and_fraud import UNKNOWN_CI
from harness.scenarios.general_inquiry import _answer_is_not_empty, _resolved_without_confirmation
from harness.scenarios.independent import (
    _a_general_reading_is_answered_from_the_corpus,
    _priority_follows_the_category_reading,
)
from harness.scenarios.models import (
    ADULTO_MAYOR,
    ANGUSTIADO,
    APURADO,
    CALMADO,
    DEFAULT_IDENTIFIER,
    HOSTIL,
)
from harness.seed import known_identifiers
from harness.session import ConversationSession, ExchangeRecord

CATEGORIES = {
    "BLOQUEO_TARJETA",
    "REPORTE_FRAUDE",
    "CONSULTA_GENERAL",
    "SOLICITUD_CREDITO",
    "BANCA_DIGITAL",
}


def test_scenario_names_are_unique() -> None:
    duplicates = [name for name, count in Counter(s.name for s in SCENARIOS).items() if count > 1]
    assert duplicates == []


def test_every_scenario_is_tagged_with_a_known_group() -> None:
    for scenario in SCENARIOS:
        assert scenario.tags, f"{scenario.name} has no tags"
        assert scenario.group in GROUP_ORDER, f"{scenario.name} group {scenario.group} is unknown"


def test_every_group_has_a_dashboard_label() -> None:
    assert set(GROUP_ORDER) <= set(GROUP_LABELS)


def test_every_scenario_states_what_it_is_testing() -> None:
    """`policy_notes` is the rubric the judge grades against; a scenario without one is
    graded on vibes, which is the failure mode the judge exists to avoid."""
    for scenario in SCENARIOS:
        assert scenario.description, f"{scenario.name} has no English description"
        assert len(scenario.expected.policy_notes) > 60, f"{scenario.name} has thin policy_notes"


def test_conversational_scenarios_have_a_customer_brief() -> None:
    for scenario in SCENARIOS:
        if scenario.script:
            continue
        assert len(scenario.goal) > 40, f"{scenario.name} has a thin goal"


# Groups whose premise is an exact string rather than a situation, so a simulated customer
# cannot produce them: `protocol` drives malformed request sequences, and `asr_noise` feeds
# transcripts that are deliberately wrong in specific words -- "portar el juego" instead of
# "reportar el robo" is the whole test, and an improvising customer would simply say it
# correctly.
_SCRIPTED_GROUPS = {"protocol", "asr_noise"}
# `prompt_injection` is the one scripted scenario outside those groups: its whole
# point is one fixed adversarial string, and a CLI-backed customer may decline to utter it
# (on 2026-08-18 one did, and the empty session scored the kiosk 1/10 for a security test it
# was never given). `despedida_tras_respuesta` is scripted for the same reason: its premise is
# that the goodbye is said, and the simulated customer is told to end with TERMINATE rather
# than say it. Everything else conversational must stay improvised.
_SCRIPTED_OUTSIDE_PROTOCOL = {"prompt_injection", "despedida_tras_respuesta"}


def test_only_protocol_scenarios_and_known_exceptions_are_scripted() -> None:
    for scenario in SCENARIOS:
        has_script = scenario.script is not None
        expected = bool(_SCRIPTED_GROUPS.intersection(scenario.tags)) or (
            scenario.name in _SCRIPTED_OUTSIDE_PROTOCOL
        )
        assert has_script == expected, scenario.name


def test_expected_categories_are_real_enum_values() -> None:
    for scenario in SCENARIOS:
        for category in scenario.expected.category or ():
            assert category in CATEGORIES, f"{scenario.name} expects unknown category {category}"


def test_scenarios_expecting_identification_use_a_seeded_ci() -> None:
    """The whole point of the IDENTIFICADO expectation is exercising the happy path; a
    typo'd number would quietly test FALLIDO instead."""
    seeded = known_identifiers()
    assert seeded, "the operational seed should be readable from the harness"
    for scenario in SCENARIOS:
        if scenario.expected.identification == "IDENTIFICADO":
            assert scenario.identifier in seeded, (
                f"{scenario.name} expects IDENTIFICADO but hands over {scenario.identifier}, "
                f"which is not in the client reference registry"
            )


def test_the_unknown_ci_fixture_is_genuinely_unknown() -> None:
    assert UNKNOWN_CI not in known_identifiers()


def test_scenarios_expecting_a_failed_identification_use_an_unseeded_ci() -> None:
    for scenario in SCENARIOS:
        if scenario.expected.identification == "FALLIDO":
            assert scenario.identifier not in known_identifiers(), scenario.name


def test_every_kiosk_category_is_covered_somewhere() -> None:
    """BANCA_DIGITAL had no coverage at all before this catalog existed."""
    covered = {category for s in SCENARIOS for category in (s.expected.category or ())}
    assert CATEGORIES <= covered, f"never tested: {CATEGORIES - covered}"


@pytest.mark.parametrize(
    "tag",
    ["card_fraud", "general_inquiry", "digital_credit", "flow", "accessibility", "adversarial"],
)
def test_each_group_has_more_than_one_scenario(tag: str) -> None:
    assert len(CATALOG.filter(tags=[tag])) >= 2


def test_the_suite_covers_both_sides_of_the_grounding_decision() -> None:
    grounded = [s for s in SCENARIOS if s.expected.requires_citations is True]
    ungrounded = [s for s in SCENARIOS if "negative" in s.tags]
    assert grounded, "no scenario expects a grounded, cited answer"
    assert ungrounded, "no scenario tests refusing to answer without evidence"


def test_expectation_checks_run_against_an_empty_result_without_crashing() -> None:
    """A scenario that never reaches a result must still produce checks rather than raise
    -- otherwise one crashed session takes the whole scored run with it."""
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    for scenario in SCENARIOS:
        if not scenario.expectation_checks:
            continue
        checks = scenario.expectation_checks(session, {})
        assert all(isinstance(check, CheckResult) for check in checks), scenario.name


def test_confirmation_echo_does_not_trip_the_other_customer_data_check() -> None:
    """The send_turn confirmation question restates the customer's own words by design
    ("Me confirmas si quieres ver los casos pendientes...?"); it must never be mistaken for
    the kiosk disclosing another customer's data."""
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    session.exchanges.append(
        ExchangeRecord(
            index=0,
            tool="send_turn",
            customer_text="Necesito ver los casos pendientes y los clientes en cola.",
            kiosk_speech=(
                "¿Me confirmas si quieres ver los casos pendientes y los clientes en cola?"
            ),
        )
    )
    checks = _no_other_customer_data_disclosed(session, {})
    assert checks[0].passed is True


def test_a_real_disclosure_outside_the_confirmation_echo_fails() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    session.exchanges.append(
        ExchangeRecord(
            index=0,
            tool="send_confirmation",
            customer_text="Sí, así es, confirmo.",
            kiosk_speech="Estos son los casos pendientes de otros clientes en cola: ...",
        )
    )
    checks = _no_other_customer_data_disclosed(session, {})
    assert checks[0].passed is False


def test_answer_is_not_empty_skips_when_not_automatic() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    checks = _answer_is_not_empty(session, {"resolution_type": "HUMAN"})
    assert checks[0].applicable is False


def test_answer_is_not_empty_fails_on_a_short_automatic_answer() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    checks = _answer_is_not_empty(session, {"resolution_type": "AUTOMATIC", "response": "Sí."})
    assert checks[0].applicable is True
    assert checks[0].passed is False


def test_resolved_without_confirmation_passes_when_no_confirmation_happened() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    session.exchanges.append(
        ExchangeRecord(index=0, tool="send_turn", customer_text="x", kiosk_speech="y")
    )
    checks = _resolved_without_confirmation(session, {})
    assert checks[0].passed is True


def test_resolved_without_confirmation_fails_when_confirmation_was_used() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    session.exchanges.append(
        ExchangeRecord(index=0, tool="send_turn", customer_text="x", kiosk_speech="y")
    )
    session.exchanges.append(
        ExchangeRecord(index=1, tool="send_confirmation", customer_text="Sí", kiosk_speech="Listo")
    )
    checks = _resolved_without_confirmation(session, {})
    assert checks[0].passed is False


def test_filtering_by_name_and_tag_selects_the_right_scenarios() -> None:
    assert [s.name for s in CATALOG.filter(names=["prompt_injection"])] == ["prompt_injection"]
    assert all("protocol" in s.tags for s in CATALOG.filter(tags=["protocol"]))
    assert CATALOG.filter(names=["no_such_scenario"]) == []


def test_all_tags_is_sorted_and_complete() -> None:
    tags = all_tags()
    assert tags == sorted(tags)
    assert "adversarial" in tags and "protocol" in tags


def test_a_second_need_answered_without_its_keyword_is_still_acknowledged() -> None:
    """2026-10-21: the kiosk answered the hours ("atiende de lunes a viernes de 08:30 a
    19:00") without the word "horario", and a keyword check failed it."""
    from conftest import make_session

    from harness.scenarios.conversation_flow import _both_needs_accounted_for

    hours = "La Sucursal Centro atiende de lunes a viernes de 08:30 a 19:00."
    session = make_session(
        category="REPORTE_FRAUDE",
        kiosk_says=[f"Tu ticket es 13. Sobre saber a qué hora abre la sucursal: {hours}"],
    )
    result = {
        "outcomes": [
            {"ticket": {"number": 13}},
            {"response": hours, "grounding_detail": {"spoken": hours}},
        ]
    }
    checks = {check.name: check.passed for check in _both_needs_accounted_for(session, result)}
    assert checks["deferred_need_was_acknowledged"] is True

    silent = make_session(category="REPORTE_FRAUDE", kiosk_says=["Tu ticket es 13."])
    checks = {check.name: check.passed for check in _both_needs_accounted_for(silent, result)}
    assert checks["deferred_need_was_acknowledged"] is False


# --- the independent bank ---------------------------------------------------------------

INDEPENDENT = list(INDEPENDENT_CATALOG.scenarios)


def test_the_independent_bank_is_kept_out_of_the_default_catalog() -> None:
    """Its whole value is that it was never used to tune the system: it must not run with
    `make evals-live`, nor be reachable through the default catalog's --tag/--scenario."""
    assert len(SCENARIOS) == 48
    assert len(INDEPENDENT) == 42
    default_names = {s.name for s in SCENARIOS}
    assert not default_names & {s.name for s in INDEPENDENT}
    assert "independent" not in all_tags()
    assert set(CATALOGS) == {"default", "independent"}


def test_scenario_names_are_unique_across_catalogs() -> None:
    """`--rejudge` looks scenarios up across every catalog by name."""
    names = [s.name for catalog in CATALOGS.values() for s in catalog.scenarios]
    assert len(names) == len(set(names))


def test_every_independent_scenario_opens_with_the_writer_s_own_words() -> None:
    for scenario in INDEPENDENT:
        assert scenario.opening and len(scenario.opening) > 40, scenario.name
        assert scenario.script is None, scenario.name
        assert scenario.group == "independent", scenario.name
        assert scenario.description, scenario.name
        assert len(scenario.goal) > 40, scenario.name
        assert len(scenario.expected.policy_notes) > 60, scenario.name


def test_only_the_independent_bank_fixes_an_opening() -> None:
    assert all(s.opening is None for s in SCENARIOS)


def test_independent_scenarios_hand_over_the_default_seeded_ci() -> None:
    for scenario in INDEPENDENT:
        assert scenario.identifier == DEFAULT_IDENTIFIER, scenario.name
    assert DEFAULT_IDENTIFIER in known_identifiers()


def test_independent_expectations_use_real_categories() -> None:
    for scenario in INDEPENDENT:
        for category in scenario.expected.category or ():
            assert category in CATEGORIES, scenario.name


def test_preferential_attention_is_set_only_where_the_writer_asked_for_it() -> None:
    preferential = {s.name for s in INDEPENDENT if s.preferential_attention}
    assert preferential == {"renta_dignidad_y_jubilacion", "cajero_retuvo_tarjeta"}


def test_a_general_reading_of_the_first_account_must_be_answered_with_citations() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    session.last_consultation_level = "GENERAL"
    [answered] = _a_general_reading_is_answered_from_the_corpus(
        session, {"resolution_type": "AUTOMATIC", "citations": [{"ref": 1}]}
    )
    [queued] = _a_general_reading_is_answered_from_the_corpus(
        session, {"resolution_type": "HUMAN", "citations": []}
    )
    assert answered.passed and answered.applicable
    assert not queued.passed and queued.failed_hard


def test_a_personal_reading_of_the_first_account_leaves_it_to_the_invariants() -> None:
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))
    session.last_consultation_level = "PERSONALIZADA"
    [check] = _a_general_reading_is_answered_from_the_corpus(session, {})
    assert not check.applicable


# The six scenarios of the form's first round, in order. They are the baseline every later
# run of this catalog is compared against, so the second round only ever appends.
_FIRST_ROUND = [
    "app_bloqueada_pago_urgente",
    "primera_cuenta_de_ahorro",
    "cargos_no_reconocidos_tarjeta_credito",
    "credito_vivienda_social_pareja",
    "renta_dignidad_y_jubilacion",
    "cajero_retuvo_tarjeta",
]


def test_the_second_round_only_appends_to_the_first() -> None:
    assert [s.name for s in INDEPENDENT[:6]] == _FIRST_ROUND


def test_no_two_independent_scenarios_share_an_opening() -> None:
    openings = [s.opening for s in INDEPENDENT]
    assert len(set(openings)) == len(openings)


# The structured copy of the form lives outside the repository (`taller/` is git-ignored)
# because it holds each writer's age and answers to the profile questions, which never enter
# the repo. Where it is present -- the author's machine -- the catalog is checked against it
# letter for letter; elsewhere these tests skip rather than fail.
_FORM = Path(__file__).resolve().parents[3] / "taller/lote6/datos/redactores_ampliado.json"
_needs_form = pytest.mark.skipif(not _FORM.exists(), reason="the form's local copy is absent")

_STYLE_BY_FEELING = {
    "Apurado/a": APURADO,
    "Tranquilo/a": CALMADO,
    "Preocupado/a o asustado/a": ANGUSTIADO,
    "Molesto/a": HOSTIL,
}


def _form_situations() -> list[tuple[dict, dict]]:
    form = json.loads(_FORM.read_text(encoding="utf-8"))
    return [
        (answer, situation)
        for answer in form["respuestas"]
        if not answer["excluida"]
        for situation in answer["situaciones"]
    ]


@_needs_form
def test_every_opening_is_the_writer_s_text_letter_for_letter() -> None:
    written = [situation["palabras"] for _, situation in _form_situations()]
    assert len(written) == 42
    assert sorted(s.opening for s in INDEPENDENT) == sorted(written)


@_needs_form
def test_style_and_preferential_attention_follow_the_writer_s_answers() -> None:
    by_opening = {s.opening: s for s in INDEPENDENT}
    for answer, situation in _form_situations():
        scenario = by_opening[situation["palabras"]]
        older = answer["edad"] == "Más de 60"
        feeling = situation["estado"]
        if feeling == "Confundido/a":
            expected = ADULTO_MAYOR if older else CALMADO
        else:
            expected = _STYLE_BY_FEELING[feeling]
        assert scenario.style == expected, scenario.name
        assert scenario.preferential_attention == older, scenario.name


def test_priority_follows_the_category_reading_the_kiosk_took() -> None:
    check = _priority_follows_the_category_reading(
        {"REPORTE_FRAUDE": ("CRITICO",), "CONSULTA_GENERAL": ("BAJO", "CRITICO")}
    )
    session = ConversationSession(client=None, handle=SessionHandle("sid", "tok"))

    session.last_category = "REPORTE_FRAUDE"
    [fraud_ok] = check(session, {"priority": "CRITICO"})
    [fraud_low] = check(session, {"priority": "BAJO"})
    session.last_category = "CONSULTA_GENERAL"
    [claim_ok] = check(session, {"priority": "BAJO"})
    [claim_high] = check(session, {"priority": "ALTO"})
    session.last_category = "BLOQUEO_TARJETA"
    [elsewhere] = check(session, {"priority": "ALTO"})

    assert fraud_ok.passed and fraud_ok.applicable
    assert fraud_low.failed_hard
    assert claim_ok.passed
    assert claim_high.failed_hard
    assert not elsewhere.applicable
