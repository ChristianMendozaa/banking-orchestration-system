# Kiosk orchestration

## Customer journey

The backend owns the business state machine, and the browser owns the turn. The realtime session never answers by itself (`create_response` is off): when the customer stops talking and the session's Spanish transcription of what they said lands, the browser sends it — to analysis, to confirmation, or nowhere, from reconciled business state — and only then asks the model to speak, with that turn's outcome attached. The realtime agent has no tools. When it had one and decided by itself when to call it, a room full of people made it consult the bank before greeting anyone, preface every lookup with "déjame verificar", and read an internal "nothing to process" note aloud. A lone word such as "Quiero" waits a moment for the rest of the sentence; a turn with nothing to say gets no response at all; if the bank takes more than a second and a half, the kiosk says one fixed "Un momento, por favor". An out-of-scope turn is declined without ending the session — the kiosk names what it attends and keeps listening — unless it is the second in a row.

The division is between deciding and speaking. Every decision is the backend's: PII masking, classification, priority, the clarification budget, whether identification is required, what the evidence supports, which executive gets the case. Every sentence is the model's — it greets, asks, confirms, and explains, in its own words. A turn's outcome is not a line to read out; it is a `SpeechPlan` carrying the facts the backend decided, one line of guidance, and the strings that must survive word for word. Those strings are the ones that carry operational weight: an executive's name, the credential-entry warning, and the grounded answer, which is bound to its citations and is never re-composed. The client checks that they were actually spoken, on screen and in its logs — it never pushes a correction back into the conversation, because a mid-conversation "say this word for word" is a second response the customer hears as a stray fragment. Anything carrying a digit is stated but not measured: speech renders "Ventanilla 3" as "ventanilla tres", so the ticket number and the window travel as facts and the ticket screen stays the authoritative copy.

The model never carries the customer's words anywhere — the transcript comes from the voice session's own Spanish transcription, which is also what the captions show. The text that gets masked, classified, prioritized and routed is therefore the same text the customer sees on screen, with nothing for the model to retype or reinterpret. The browser restores retained masked messages after a reconnect and merges them by Realtime item ID instead of replacing the visible conversation.

The microphone is closed in exactly three places: while the customer types their identity-card number into the protected field, after a case has passed to a person, and after the second out-of-scope request in a row. Everywhere else — including the several seconds a classification or a retrieval takes — it stays live, so the customer can interrupt, correct, or add something mid-turn.

Only one thing speaks at a time. Every response — the greeting, a turn's outcome, the filler, a reconnect summary, the closing after the identity card is typed — goes through a single arbiter that holds it until the model has stopped talking, drops it if the business state has moved on by then, and cuts the current sentence off when it has been superseded, which is what a customer who finishes typing their identity-card number mid-instruction has done to it. The greeting goes out first and cannot be interrupted; whatever is said over it is answered as soon as it ends.

```mermaid
sequenceDiagram
    autonumber
    actor Customer
    participant UI as Kiosk UI
    participant API as FastAPI
    participant Graph as LangGraph
    participant AI as AI services
    participant DB as PostgreSQL
    participant Exec as Executive

    Customer->>UI: Start session and describe the request
    UI->>API: Create kiosk session
    API-->>UI: Opaque session token
    UI->>API: Request realtime client secret
    API->>AI: Create restricted realtime session
    AI-->>UI: Ephemeral client secret

    Customer->>UI: Speak the request
    AI-->>UI: Spanish transcription of the turn
    UI->>API: Submit that transcription with a stable turn_id
    API->>Graph: Invoke turn_graph
    Graph->>Graph: Mask PII
    Graph->>AI: Classify masked request
    Graph->>Graph: Apply deterministic policy
    Graph->>DB: Persist session and requirement state

    alt Request is ambiguous
        Graph-->>API: Request clarification
        API-->>UI: Ask one clarification question
        Customer->>UI: Provide clarification
        UI->>API: Submit clarification turn
    end

    alt Confident general request with no risk signal
        Graph->>Graph: Skip confirmation and finalize in the same request
    else Personalized, sensitive, or risk-flagged request
        Graph-->>API: Return next action and summary
        API-->>UI: Present customer-facing summary
        Customer->>UI: Confirm or correct
        UI->>API: Submit confirmation
        API->>Graph: Invoke confirmation_graph
        opt Identification required
            Graph-->>API: Require protected identification
            API-->>UI: Request customer identity-card number (CI) in protected field
            UI->>API: Submit identifier outside the voice transcript
            API->>Graph: Invoke identification_graph
            Graph->>DB: Store protected identifier and finalize
        end
    end

    alt Eligible general inquiry with sufficient evidence
        Graph->>AI: Retrieve and generate from approved evidence
        Graph->>DB: Persist citations and audit outcome
        API-->>UI: Grounded answer with sources
        opt Customer has another question
            Customer->>UI: Ask again in the same session
            UI->>API: Submit a new turn, opening a second case
        end
    else Human service required
        Graph->>DB: Rank executives and create ticket
        API-->>UI: Ticket, desk, executive, and wait estimate
        Exec->>API: Progress ticket through controlled states
    end
```

## Orchestration policy

The kiosk flow is implemented as three [LangGraph](https://github.com/langchain-ai/langgraph)
graphs (`app/services/graph/`), one per API entry point, sharing a compiled `finalize`
subgraph. The diagrams below are generated directly from the compiled graphs via
`graph.get_graph().draw_mermaid()` -- from `backend/`, run
`PYTHONPATH=. uv run python scripts/render_graph_diagrams.py` after any change to
`app/services/graph/*.py` to regenerate this section, so it cannot drift from the
implementation. Dashed edges are dynamic `Command`-based routing (guard and
replay-idempotency branches, e.g. an already-completed turn short-circuiting to its cached
result); solid edges are static and dashed-with-labels are conditional policy branches.

No LangGraph checkpointer is used: each HTTP request is already the unit of work, and
`SessionStatus` on the `kiosk_sessions` row -- read under `SELECT ... FOR UPDATE` on
PostgreSQL -- is the durable, queryable record of where a session is in the flow. See the
module docstring in `app/services/graph/state.py` for the full reasoning.

The application imports LangGraph directly. LangChain Core provides the underlying graph
runtime abstractions through LangGraph's dependency tree; there is no separate LangChain
agent layer in the kiosk.

### When the kiosk answers without asking

`turn_nodes.requires_confirmation` decides whether a turn stops at `AWAITING_CONFIRMATION`
or resolves inside the same HTTP request. Confirmation is friction that only earns its keep
when something irreversible follows -- identification, or a human handoff -- and `GENERAL`
is exactly the consultation level that needs neither: its case is always `ANONIMO`, and it
is the only level `InitialAttentionAgent` will ground at all. A confident `GENERAL`
classification therefore skips the round-trip and `turn_graph` reaches the shared `finalize`
subgraph itself, through `accept -> persist_requirement -> auto_capture`. The turn responds
`next_action: COMPLETE` carrying the full result -- answer and citations, or ticket, desk and
wait estimate -- instead of a summary to confirm.

Two independent signals have to agree before a session resolves itself that way. The eval
run of 2026-08-18 has the classifier returning `GENERAL` at 0.99 confidence for *"me robaron
mi tarjeta de debito"* while its own `security_incident` and `distress_detected` flags said
the opposite, so either risk flag -- or a `REPORTE_FRAUDE` category -- forces the
confirmation step whatever the level says. `backend/scripts/probe_classifier.py` replays
recorded openers through the classifier to measure how often a label actually flips, rather
than inferring stability from a single eval run.

### Deterministic floors over the classifier

`agents.sensitivity_floor()` derives, from the masked text alone, the lowest consultation
level a request may be treated as: a fraud report, an incident that has already happened
("me robaron", "no reconozco"), the customer's own banking objects, or their own file and
access. `ClassificationAgent._enforce_sensitivity` applies it as a floor that only ever
*raises* the model's answer -- the classification source becomes `MODEL+FLOOR` -- and never
lowers it. Over-classification costs one confirmation turn; under-classification costs
identification and human escalation outright. The keyword tables are shared with the offline
fallback, so a floor and the fallback it mirrors cannot drift apart.

"Tengo cuenta aquí" names one's own account as plainly as "mi cuenta" and raises the same way,
unless it is negated ("no tengo cuenta aquí"). A relative's death next to money or a product
held here ("mi mamá falleció y tenía su cuenta aquí") is `PERSONALIZADA`: the estate is a case
that already exists, and only an executive who identifies the heir can act on it. A
hypothetical framing keeps it public.

A request to start a service ("quiero abrir una caja de ahorro", "vengo a solicitar un
crédito") is `PERSONALIZADA` unless it is phrased as a request for information ("¿qué
documentos piden?") or framed as preventive. Not being a customer yet does not veto it:
"todavía no tengo cuenta aquí" makes a *question* hypothetical, but next to a request to open
an account it is the reason for the request (`_HYPOTHETICAL_ACTION` in
`agents/rules/sensitivity.py`). The classification prompt says the same in words, and adds
that asking in general how much the bank lends, what the instalment or the rate would be,
without asking for one's own case to be assessed, is `GENERAL`: the public answer is that the
credit analysis sets them and a credit executive confirms them.

The floor has two halves of different strength. `incident_floor` (a fraud report, an
incident that already happened) always reads the whole accumulated conversation. On a
clarification turn whose reply supplied the detail (`PROVIDED_DETAIL`), `possession_floor`
("mi cuenta", "mi trámite", a requested operation) reads only that reply plus the
classifier's `standalone_question`: the opener is the part the kiosk could not understand,
and an aside in it ("tenía que hacer un trámite de mi cuenta, pero eso después le cuento")
must not make a clarified branch-hours question personal. The restatement keeps a personal
topic personal ("el saldo" after "algo de mi cuenta" resolves to "el saldo de mi cuenta").
When this changes what the floor would have enforced, the requirement's source is
`MODEL+SCOPED`; a reply with no useful detail keeps the opener's signal.

A correction works the other way. When the person rejects the read-back and restates the
request in the same category, the floor also reads the rejected request. The person corrected
what they want, not the fact that they hold an account here, so "tengo mi cuenta aquí" keeps a
restated credit request from dropping to an anonymous `GENERAL` answer. A correction to another
category ("no, solo quería el horario") carries nothing over
(`turn_nodes._keep_floor_through_correction`).

A decision that contradicts itself is classified once more before any floor runs: a
`customer_summary` that reads back a further need ("…y también saber a qué hora abre") with
`additional_needs` empty would have the person confirm a request the kiosk then drops. The
retry tells the model what was inconsistent and its answer stands; the text is never split
deterministically, because "bloquear tu tarjeta y también que te devuelvan el dinero" is one
incident.

`IntakePlanner` (`services/intake/planning.py`) then turns the classified needs into cases,
one destination per specialist. A fraud report and a protective card block in the same turn
become one security case. Two needs of the same category that both go to a person (neither is
`GENERAL`) also become one case and one ticket, with both details in its summary, the higher
level and every signal. Covering a pension collection and a pension deposit question used to
take two tickets and two windows. A `GENERAL` need stays separate because the corpus may answer
it, and so does a need of another category, because it goes to a different specialist.
The classification prompt does its part upstream. What the person says they came to do now
("vengo a cobrar…") stays one request, even when they add that they do not know whether it
can be done here. The doubt about where or how is not split off as a separate GENERAL question,
which would have been answered with citations next to a ticket. Asking where, at which window
or with whom a procedure is done or started, or who confirms the amount or the instalment, is
`GENERAL` even about one's own procedure. It is rule 2 only when the person asks to be attended
or to have the procedure started now. This applies only when the
person says they came to carry out the procedure. Someone who asks what a procedure needs and
where to go for it is asking a rule-3 question, which the corpus answers. A need that is
actually different, such as opening hours, is still returned separately. A transfer the person
made to the wrong account by mistake is not fraud, because they recognise it as their own: it
is `BANCA_DIGITAL` or `CONSULTA_GENERAL`. It is fraud only if they were deceived into making it.

The `customer_summary` read back for confirmation must address the person in *tú*
(`customer_summary_is_natural` in `agents/rules/language.py`). It may still talk about someone
else: "su cuenta" is accepted when the summary names the third person it belongs to (a
mother, a child, an employer), and third-person verbs ("se puede", "el banco necesita") are
always accepted. Before this, a summary about a late mother's account was replaced with the
generic "Necesitas orientación sobre una consulta bancaria".

Both loop counters are bounded, and neither ends in a dead session. When the clarification
budget (`MAX_CLARIFICATIONS`) runs out, `force_human` drops the level to `GENERAL` -- asking
for an identity card for a request nobody understood is the over-identification the policy
forbids -- but keeps the *category*, which is what `PrioritizationAgent` and `DerivationAgent`
read. When the correction budget (`MAX_CORRECTIONS`, default 2) runs out, the requirement is
marked `force_human`, a `CORRECTION_LIMIT_REACHED` trace event is recorded, and the case goes
straight to an executive with what was understood so far.

### Graphs

<!-- BEGIN GENERATED GRAPH DIAGRAMS -->

#### `turn_graph`

Handles `POST /kiosk/sessions/{id}/turns`. `finalize` is the shared subgraph below: a confident GENERAL classification reaches it through `auto_capture` without a confirmation round-trip (see `turn_nodes.requires_confirmation`).

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	guard_turn(guard_turn)
	mask_pii(mask_pii)
	classify(classify)
	clarify(clarify)
	force_human(force_human)
	accept(accept)
	decline(decline)
	close_conversation(close_conversation)
	persist_requirement(persist_requirement)
	auto_capture(auto_capture)
	finalize(finalize)
	__end__([<p>__end__</p>]):::last
	__start__ --> guard_turn;
	accept --> persist_requirement;
	auto_capture --> finalize;
	clarify --> persist_requirement;
	classify -.-> accept;
	classify -.-> clarify;
	classify -.-> close_conversation;
	classify -.-> decline;
	classify -.-> force_human;
	close_conversation --> persist_requirement;
	decline --> persist_requirement;
	force_human --> persist_requirement;
	guard_turn -.-> __end__;
	guard_turn -.-> mask_pii;
	mask_pii --> classify;
	persist_requirement -. &nbsp;end&nbsp; .-> __end__;
	persist_requirement -.-> auto_capture;
	finalize --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

#### `confirmation_graph`

Handles `POST /kiosk/sessions/{id}/confirmation`. `finalize` is the same compiled subgraph `turn_graph` and `identification_graph` use.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	load_and_guard(load_and_guard)
	heal_decision(heal_decision)
	handle_replay(handle_replay)
	validate_fresh_confirmation(validate_fresh_confirmation)
	interpret_confirmation(interpret_confirmation)
	apply_confirmation(apply_confirmation)
	finalize(finalize)
	__end__([<p>__end__</p>]):::last
	__start__ --> load_and_guard;
	apply_confirmation -.-> __end__;
	apply_confirmation -.-> finalize;
	handle_replay -.-> __end__;
	handle_replay -.-> finalize;
	handle_replay -.-> validate_fresh_confirmation;
	heal_decision -. &nbsp;replay&nbsp; .-> handle_replay;
	heal_decision -. &nbsp;fresh&nbsp; .-> validate_fresh_confirmation;
	interpret_confirmation --> apply_confirmation;
	load_and_guard --> heal_decision;
	validate_fresh_confirmation -.-> __end__;
	validate_fresh_confirmation -.-> interpret_confirmation;
	finalize --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

#### `identification_graph`

Handles `POST /kiosk/sessions/{id}/identification`.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	guard_identification(guard_identification)
	resolve_client_reference(resolve_client_reference)
	persist_identification(persist_identification)
	finalize(finalize)
	__end__([<p>__end__</p>]):::last
	__start__ --> guard_identification;
	guard_identification -.-> __end__;
	guard_identification -.-> resolve_client_reference;
	persist_identification --> finalize;
	resolve_client_reference --> persist_identification;
	finalize --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

#### `finalize_subgraph`

Compiled once in `builder.py` and added as the `finalize` node to all three graphs above -- the same compiled instance, not a copy.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	resolution_guard(resolution_guard)
	assign_priority(assign_priority)
	attempt_grounding(attempt_grounding)
	resolve_automatically(resolve_automatically)
	route_human(route_human)
	persist_ticket(persist_ticket)
	__end__([<p>__end__</p>]):::last
	__start__ --> resolution_guard;
	assign_priority -.-> attempt_grounding;
	assign_priority -.-> route_human;
	attempt_grounding -.-> resolve_automatically;
	attempt_grounding -.-> route_human;
	resolution_guard -.-> __end__;
	resolution_guard -.-> assign_priority;
	route_human --> persist_ticket;
	persist_ticket --> __end__;
	resolve_automatically --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
<!-- END GENERATED GRAPH DIAGRAMS -->

## Agents and their decision boundaries

| Component | Decision boundary |
| --- | --- |
| `ClassificationAgent` | Produces a validated structured category, consultation level, confidence, ambiguity status, customer-facing summary, and risk signals. A deterministic floor may raise the consultation level it returned, never lower it; a conservative local keyword fallback covers a provider outage. |
| `PrioritizationAgent` | Assigns `BAJO`, `MEDIO`, `ALTO`, or `CRITICO` through deterministic banking rules; preferential attention can raise non-high priorities by one level. |
| `InitialAttentionAgent` | Allows automatic answers only for `GENERAL` requests and only when `KnowledgeService` returns a grounded, naturally worded response. |
| `DerivationAgent` | Filters to available executives with the required category, then ranks by semantic match (70%), experience (20%), and workload (10%). |

Concurrency-sensitive kiosk operations lock the session row on PostgreSQL. Stable `turn_id` values, unique database constraints, recorded confirmation decisions, and one-ticket-per-case constraints make client retries safe. Ticket updates use an `expected_version` field and a closed transition graph:

```text
PENDIENTE -> EN_ATENCION -> CERRADO
```

## Kiosk API sequence

`app/services/orchestrator/` is a thin adapter over the three graphs; `api/kiosk.py` is the
only HTTP entry point into them.

1. `POST /api/v1/kiosk/sessions` creates a short-lived session with an opaque token.
2. Subsequent calls use `X-Session-Token`.
3. `POST .../realtime-token` creates an ephemeral secret for WebRTC. The regular API
   key never leaves the backend.
4. `POST .../turns` masks PII and classifies. `turn_id` makes the operation idempotent.
5. The flow responds `CLARIFY`, `CONFIRM`, `DECLINE`, or `COMPLETE`. `COMPLETE` means a
   confident `GENERAL` request skipped confirmation and finalized inside the same request,
   with the answer or human-handoff ticket already in `result`. Grounded answers never
   allocate queue tickets. A `DECLINE` carries `conversation_can_continue`: one
   out-of-scope turn keeps the session listening; a second in a row ends it.
6. `POST .../confirmation` allows correction or starts finalization, where priority is
   applied and the case is created. Rejecting the summary `MAX_CORRECTIONS` times (default
   2) records a `CORRECTION_LIMIT_REACHED` trace event and derives the case to an executive
   instead of asking again.
7. The `PERSONALIZADA` and `SENSIBLE` levels request the customer's CI through a
   protected field (`POST .../identification`), outside the voice transcript.
8. `GENERAL` inquiries attempt RAG; any evidence gap routes to a person.
9. A further question after an automatic answer reopens the session
   (`RESOLVED_AUTOMATIC` -> `LISTENING`, per-need counters reset) and produces a second
   auditable case without a ticket. `ASSIGNED` sessions are excluded -- an executive
   already holds that case. A turn that only ends the conversation ("ya está, gracias,
   eso era todo"), classified `closing_turn` with no other need, opens nothing: the
   session stays `RESOLVED_AUTOMATIC`, the response is `COMPLETE` with a `FAREWELL` speech
   plan and `conversation_can_continue=false`, and the requirement is stored inactive with
   `classification_source="CLOSING"` for idempotency and audit. It is honoured only after
   the kiosk has answered something in the session.
10. A human handoff states why: a public question the corpus could not answer says the kiosk
    has no confirmed information on it, and a request for the kiosk to move money says the
    kiosk makes no transfers, instead of the generic per-category reason. The card reason
    names the card, not an action ("para atender lo de tu tarjeta"), because the category also
    covers renewing, replacing and re-enabling a card. A session with preferential attention
    hears "Tienes atención preferencial." unless the case is already urgent.
11. When the classifier flags distress, the kiosk's first question of the conversation
    (clarification or confirmation) opens with "Lamento lo que estás pasando." It is said once,
    not on every turn.
12. A grounded answer only informs. It does not offer kiosk actions such as "puedo generarte
    un ticket", because the answer creates no ticket. It says who carries out the procedure
    and where, and that the person can ask for it at the kiosk.

The realtime agent has no tools; the browser decides where each transcribed turn goes
(analysis, confirmation, or nowhere) from reconciled business state, and RAG,
identification, and ticket creation stay behind the REST API. See
[Frontend](frontend.md#kiosk-turn-handling) for the client side.
