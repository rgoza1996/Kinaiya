"""Native ordering rules for speech-turn records (#744).

The Session journal enforces the order; prompts, models and callers cannot. No
record here starts inference, playback or Agent work, and a stored decision must
still be rechecked against current state before any effect.
"""

from packages.contracts.models import JournalEntry
from packages.contracts.speech_turns import (
    AGENT_KIND,
    DIRECTIVE_KIND,
    REFUSAL_KIND,
    RESPOND,
    RESULT_KIND,
    SPEECH_KIND,
    SPEECH_TURN_MODELS,
    WAITING,
)
from packages.providers.disclosure import combine_scopes
from services.session.store import JournalError

# Each partial index must repeat its query's kind term exactly to be usable.
INDEXES = """
    CREATE INDEX IF NOT EXISTS entries_speech_utterance ON entries(
        session_id,epoch,json_extract(value,'$.payload.utterance_id'),sequence)
        WHERE kind IN ('conversation.speech','routing.speech_directed','routing.speech_refused');
    CREATE INDEX IF NOT EXISTS entries_speech_directed ON entries(
        json_extract(value,'$.payload.source_event_id'),sequence)
        WHERE kind='routing.speech_directed';
    CREATE INDEX IF NOT EXISTS entries_speech_result ON entries(
        json_extract(value,'$.payload.directive_event_id'),sequence)
        WHERE kind='converse.speech_result';
    CREATE INDEX IF NOT EXISTS entries_speech_routed ON entries(session_id,epoch,sequence)
        WHERE kind='routing.speech_routed';
    CREATE INDEX IF NOT EXISTS entries_speech_routed_directive ON entries(
        json_extract(value,'$.payload.directive_event_id'),sequence)
        WHERE kind='routing.speech_routed';
    CREATE INDEX IF NOT EXISTS entries_speech_refused ON entries(
        json_extract(value,'$.payload.source_event_id'),sequence)
        WHERE kind='routing.speech_refused';
    CREATE INDEX IF NOT EXISTS entries_speech_reply ON entries(
        json_extract(value,'$.payload.speech_directive_id'),sequence)
        WHERE kind='conversation.converse'
        AND json_extract(value,'$.payload.speech_directive_id') IS NOT NULL;
"""


def _require(condition, reason):
    if not condition:
        raise JournalError(reason)


def _one(store, query, args):
    row = store.db.execute(query, args).fetchone()
    return JournalEntry.model_validate_json(row[0]) if row else None


def _by_source(store, kind, source_id):
    # `kind` is a module constant. A literal lets SQLite choose its partial index.
    return _one(
        store,
        f"SELECT value FROM entries WHERE kind='{kind}' "
        "AND json_extract(value,'$.payload.source_event_id')=? ORDER BY sequence LIMIT 1",
        (source_id,),
    )


def _directive_refused(store, source_id):
    """An Agent-stage refusal can name newer words; it must not dispose of them."""
    return _one(
        store,
        "SELECT value FROM entries WHERE kind='routing.speech_refused' "
        "AND json_extract(value,'$.payload.source_event_id')=? "
        "AND json_extract(value,'$.payload.stage')='directive' ORDER BY sequence LIMIT 1",
        (source_id,),
    )


def speech(store, session_id, epoch, utterance_id):
    return _one(
        store,
        "SELECT value FROM entries WHERE kind IN ('conversation.speech','routing.speech_directed','routing.speech_refused') "
        "AND session_id=? AND epoch=? AND json_extract(value,'$.payload.utterance_id')=? "
        "AND kind='conversation.speech' LIMIT 1",
        (session_id, epoch, utterance_id),
    )


def owns(store, session_id, epoch, utterance_id):
    """Whether this ordered flow, rather than a legacy one, owns the utterance."""
    return (
        store.db.execute(
            "SELECT 1 FROM entries WHERE kind IN ('conversation.speech','routing.speech_directed','routing.speech_refused') "
            "AND session_id=? AND epoch=? AND json_extract(value,'$.payload.utterance_id')=? LIMIT 1",
            (session_id, epoch, utterance_id),
        ).fetchone()
        is not None
    )


def result(store, directive_id):
    return _one(
        store,
        "SELECT value FROM entries WHERE kind='converse.speech_result' "
        "AND json_extract(value,'$.payload.directive_event_id')=? ORDER BY sequence LIMIT 1",
        (directive_id,),
    )


def reply_count(store, directive_id):
    return store.db.execute(
        "SELECT count(*) FROM entries WHERE kind='conversation.converse' "
        "AND json_extract(value,'$.payload.speech_directive_id')=?",
        (directive_id,),
    ).fetchone()[0]


def directed(store, source_id):
    """The first step's outcome for one source: its directive or refusal."""
    return _by_source(store, DIRECTIVE_KIND, source_id) or _directive_refused(store, source_id)


def pending_directives(store, limit):
    """Finished turns of current conversations still without an Agent decision."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise JournalError("Invalid pending-directive query bound")
    rows = store.db.execute(
        "SELECT d.value FROM entries d JOIN sessions s ON s.session_id=d.session_id "
        "WHERE d.kind='routing.speech_directed' "
        "AND d.epoch=json_extract(s.value,'$.epoch') "
        "AND json_extract(d.value,'$.payload.conversation') NOT IN "
        "('WAIT_FOR_NEXT_WINDOW','WAIT_WITH_BACKCHANNEL') "
        "AND NOT EXISTS (SELECT 1 FROM entries r WHERE r.kind='routing.speech_routed' "
        "AND json_extract(r.value,'$.payload.directive_event_id')=+d.event_id) "
        "AND NOT EXISTS (SELECT 1 FROM entries r WHERE r.kind='routing.speech_refused' "
        "AND r.session_id=d.session_id "
        "AND json_extract(r.value,'$.payload.directive_event_id')=+d.event_id) "
        "ORDER BY d.sequence LIMIT ?",
        (limit,),
    ).fetchall()
    return [JournalEntry.model_validate_json(row[0]) for row in rows]


def route_state(store, directive_id):
    """One consistent observation of everything the second step depends on."""
    directive = store.entry(directive_id)
    if directive.kind != DIRECTIVE_KIND:
        raise JournalError("Speech routing needs a directive")
    source = store.entry(directive.payload["source_event_id"])
    utterance = directive.payload["utterance_id"]
    window = store._window_row(directive.session_id, directive.epoch, utterance)
    text = None if window is None else window.payload.get("text", "")
    replies = store.db.execute(
        "SELECT value FROM entries WHERE kind='conversation.converse' "
        "AND json_extract(value,'$.payload.speech_directive_id')=? ORDER BY sequence LIMIT 64",
        (directive_id,),
    ).fetchall()
    return {
        "window": window,
        "result": result(store, directive_id),
        "replies": [JournalEntry.model_validate_json(row[0]) for row in replies],
        "superseded": window is not None
        and source.kind == "conversation.window"
        and source.payload.get("text", "") != text,
        "duplicate": window is not None and _words_routed(store, directive, utterance, text),
    }


def _legacy_routed(store, session_id, thread_id, epoch, utterance_id):
    return store.db.execute(
        "SELECT 1 FROM entries w JOIN entries d ON d.kind='routing.window_decided' "
        "AND json_extract(d.value,'$.payload.source_event_id')=+w.event_id "
        "WHERE w.kind='conversation.window' AND w.session_id=? AND w.thread_id=? AND w.epoch=? "
        "AND CASE WHEN json_valid(w.value) THEN "
        "json_extract(w.value,'$.payload.utterance_id') END=? LIMIT 1",
        (session_id, thread_id, epoch, utterance_id),
    ).fetchone()


def guard_legacy_routing(store, source):
    """Contract 1.0 combined routing cannot also act on an ordered turn."""
    _require(
        not owns(store, source.session_id, source.epoch, source.payload.get("utterance_id")),
        "Combined window routing cannot claim an ordered speech turn",
    )


def guard_window(store, request, window, role):
    """A captured clip has one transcript: Converse's, for that exact audio."""
    from services.session.live_windows import publishing

    turn = speech(store, request.session_id, request.epoch, window.utterance_id)
    if turn is None:
        return
    _require(
        role == "converse"
        and not publishing()
        and (window.window_index, window.revision) == (0, 1)
        and window.capture_ended
        and window.audio_sha256 == turn.payload["audio_sha256"]
        and window.content_scope == turn.payload["content_scope"],
        "Transcript does not match its original captured speech",
    )


def guard_reply(store, request):
    """No reply enters an ordered turn without its matching directive."""
    directive_id = request.payload.get("speech_directive_id")
    utterances = {request.payload.get("window_utterance_id")}
    for event_id in request.causes:
        cause = store.entry(event_id)
        if cause.kind in {"conversation.window", SPEECH_KIND}:
            utterances.add(cause.payload.get("utterance_id"))
    if directive_id is None:
        _require(
            not any(
                isinstance(utterance, str)
                and owns(store, request.session_id, request.epoch, utterance)
                for utterance in utterances
            ),
            "A reply to an ordered speech turn requires its directive",
        )
        return
    directive = _bound(store, request, directive_id, {DIRECTIVE_KIND})
    conversation = directive.payload["conversation"]
    expected = (
        "full"
        if conversation in RESPOND
        else "backchannel"
        if conversation == "WAIT_WITH_BACKCHANNEL"
        else None
    )
    _require(
        expected is not None and request.payload.get("speech_reply") == expected,
        "The recorded directive does not allow this reply",
    )
    _require(
        directive.payload["source_event_id"] in request.causes
        and utterances <= {None, directive.payload["utterance_id"]},
        "A reply must be caused by its directive's own speech",
    )
    _require(result(store, directive_id) is None, "This directive already has its final result")


def _bound(store, request, event_id, kinds):
    if not isinstance(event_id, str):
        raise JournalError("Speech-turn reference is invalid")
    try:
        entry = store.entry(event_id)
    except KeyError:
        raise JournalError("Speech-turn reference does not exist") from None
    _require(
        entry.kind in kinds
        and (entry.session_id, entry.thread_id, entry.epoch)
        == (request.session_id, request.thread_id, request.epoch),
        "Speech-turn reference is outside this conversation",
    )
    return entry


def _source(store, request, record, kinds):
    """The authenticated original at its current revision."""
    source = _bound(store, request, record.source_event_id, kinds)
    _require(
        source.origin == "authenticated-user"
        and source.payload.get("utterance_id") == record.utterance_id
        and (source.sequence, source.payload.get("revision", 1))
        == (record.source_sequence, record.source_revision)
        and store.resolve(source.event_id).event_id == source.event_id,
        "Speech-turn record does not bind its current authenticated speech",
    )
    return source


def _latest(store, request, utterance_id):
    return store._window_row(request.session_id, request.epoch, utterance_id)


def _validate_speech(store, request, record):
    _require(
        (record.session_id, record.thread_id, record.epoch)
        == (request.session_id, request.thread_id, request.epoch)
        and not request.causes,
        "Captured speech has the wrong conversation scope",
    )
    _require(
        not owns(store, request.session_id, request.epoch, record.utterance_id)
        and _latest(store, request, record.utterance_id) is None,
        "This utterance already has its original speech or transcript",
    )


def _validate_directive(store, request, record):
    from services.session.live_windows import guard_legacy_decision

    source = _source(store, request, record, {SPEECH_KIND, "conversation.window"})
    causes = [source.event_id]
    if source.kind == "conversation.window":
        _require(
            speech(store, request.session_id, request.epoch, record.utterance_id) is None,
            "Captured speech is directed from its original, not its transcript",
        )
        _require(
            record.transcript_event_id == source.event_id and record.evidence == "transcript",
            "A transcript window can only be judged from its transcript",
        )
        guard_legacy_decision(store, source.event_id)
        _require(
            _legacy_routed(
                store, request.session_id, request.thread_id, request.epoch, record.utterance_id
            )
            is None,
            "This utterance already has combined window routing",
        )
    elif record.transcript_event_id is not None:
        latest = _latest(store, request, record.utterance_id)
        _require(
            latest is not None and latest.event_id == record.transcript_event_id,
            "Directive evidence is not this speech's current transcript",
        )
        causes.append(latest.event_id)
    _require(request.causes == causes, "A directive must cite exactly the speech it judged")
    _require(
        _by_source(store, DIRECTIVE_KIND, source.event_id) is None
        and _directive_refused(store, source.event_id) is None,
        "This speech already has its directive or refusal",
    )


def _validate_result(store, request, record):
    directive = _bound(store, request, record.directive_event_id, {DIRECTIVE_KIND})
    _require(
        request.causes == [directive.event_id]
        and directive.payload["utterance_id"] == record.utterance_id
        and directive.payload["conversation"] in RESPOND | {"WAIT_WITH_BACKCHANNEL"},
        "This directive did not ask Converse for a reply",
    )
    _require(result(store, directive.event_id) is None, "This directive already has a result")
    _require(
        reply_count(store, directive.event_id) == record.reply_count,
        "The result does not match the recorded reply",
    )


def _newest_agent(store, request):
    return _one(
        store,
        "SELECT value FROM entries WHERE kind='routing.speech_routed' "
        "AND session_id=? AND epoch=? ORDER BY sequence DESC LIMIT 1",
        (request.session_id, request.epoch),
    )


def _words_routed(store, request, utterance_id, text):
    """The same words, not merely the same utterance, are a duplicate.

    A rolling utterance continues with new requests while Converse stays quiet.
    """
    return (
        store.db.execute(
            "SELECT 1 FROM entries d JOIN entries s "
            "ON s.event_id=json_extract(d.value,'$.payload.source_event_id') "
            "WHERE d.kind='routing.speech_routed' AND d.session_id=? AND d.epoch=? "
            "AND json_extract(d.value,'$.payload.utterance_id')=? "
            "AND json_extract(s.value,'$.payload.text')=? LIMIT 1",
            (request.session_id, request.epoch, utterance_id, text),
        ).fetchone()
        is not None
    )


def _directive_routed(store, request, directive_id):
    return (
        store.db.execute(
            "SELECT 1 FROM entries WHERE kind='routing.speech_routed' "
            "AND session_id=? AND epoch=? "
            "AND json_extract(value,'$.payload.directive_event_id')=? LIMIT 1",
            (request.session_id, request.epoch, directive_id),
        ).fetchone()
        is not None
    )


def _agent_refused(store, source_id, directive_id):
    return (
        store.db.execute(
            "SELECT 1 FROM entries WHERE kind='routing.speech_refused' "
            "AND json_extract(value,'$.payload.source_event_id')=? "
            "AND json_extract(value,'$.payload.directive_event_id')=? LIMIT 1",
            (source_id, directive_id),
        ).fetchone()
        is not None
    )


def _validate_agent(store, request, record):
    source = _source(store, request, record, {"conversation.window"})
    text = source.payload.get("text", "")
    latest = _latest(store, request, record.utterance_id)
    _require(
        latest is not None and latest.payload.get("text", "") == text and bool(text.strip()),
        "Agent routing needs the current transcript of the user's words",
    )
    directive = _bound(store, request, record.directive_event_id, {DIRECTIVE_KIND})
    directed = store.entry(directive.payload["source_event_id"])
    conversation = directive.payload["conversation"]
    _require(
        directive.payload["utterance_id"] == record.utterance_id
        and (directed.kind == SPEECH_KIND or directed.payload.get("text", "") == text),
        "Agent routing must follow the directive for the same words",
    )
    _require(conversation not in WAITING, "An unfinished turn cannot route Agent work")
    outcome = result(store, directive.event_id)
    if conversation in RESPOND:
        _require(
            (record.converse, record.converse_result_event_id)
            == (
                ("not_observed", None)
                if outcome is None
                else (outcome.payload["outcome"], outcome.event_id)
            ),
            "Agent routing must record what Converse actually did",
        )
    else:
        _require(record.converse == "not_requested", "This directive did not involve Converse")
        # Rolling windows can ignore speech that is still in progress.
        _require(
            not latest.payload.get("user_speaking", True),
            "Ignored speech is routed only after the user stops speaking",
        )
    _require(
        record.agent_route != "INTERRUPT_CURRENT_TASK"
        or directive.payload["interrupt_task_id"] != record.target_task_id,
        "The directive already interrupted this task",
    )

    scopes = [source.payload.get("content_scope", "local_only")]
    scopes.append(latest.payload.get("content_scope", "local_only"))
    causes = [source.event_id, directive.event_id]
    if outcome is not None:
        causes.append(outcome.event_id)
    _require(
        not _words_routed(store, request, record.utterance_id, text)
        and not _directive_routed(store, request, directive.event_id),
        "These words already have their Agent decision",
    )
    if record.clarifies_event_id is not None:
        newest = _newest_agent(store, request)
        _require(
            newest is not None
            and newest.event_id == record.clarifies_event_id
            and newest.thread_id == request.thread_id
            and newest.payload["agent_route"] == "CLARIFY_FIRST",
            "There is no matching request waiting for clarification",
        )
        causes.append(newest.event_id)
        scopes.append(newest.payload["content_scope"])
    _require(request.causes == causes, "Agent routing must cite exactly the records it used")
    _require(
        record.content_scope == combine_scopes(*scopes),
        "Agent routing must keep the most restrictive scope of its speech",
    )
    _require(
        not _agent_refused(store, source.event_id, directive.event_id)
        and not _agent_refused(store, directed.event_id, directive.event_id),
        "Agent routing was already refused for this speech",
    )


def _validate_refusal(store, request, record):
    source = _source(store, request, record, {SPEECH_KIND, "conversation.window"})
    if record.stage == "directive":
        from services.session.live_windows import guard_legacy_decision

        if source.kind == "conversation.window":
            guard_legacy_decision(store, source.event_id)
            _require(
                speech(store, request.session_id, request.epoch, record.utterance_id) is None,
                "Captured speech is refused at its original, not its transcript",
            )
        _require(request.causes == [source.event_id], "A refusal must cite its speech")
        _require(
            _by_source(store, DIRECTIVE_KIND, source.event_id) is None
            and _directive_refused(store, source.event_id) is None,
            "This speech already has its directive or refusal",
        )
        return
    directive = _bound(store, request, record.directive_event_id, {DIRECTIVE_KIND})
    _require(
        directive.payload["utterance_id"] == record.utterance_id
        and request.causes == [source.event_id, directive.event_id],
        "An Agent refusal must cite its speech and directive",
    )
    _require(
        not _agent_refused(store, source.event_id, directive.event_id)
        and not _directive_routed(store, request, directive.event_id),
        "This directive already has its Agent decision or refusal",
    )


_VALIDATORS = {
    SPEECH_KIND: _validate_speech,
    DIRECTIVE_KIND: _validate_directive,
    RESULT_KIND: _validate_result,
    AGENT_KIND: _validate_agent,
    REFUSAL_KIND: _validate_refusal,
}


def validate(store, request, session):
    """Run after exact idempotent replay, inside the append transaction."""
    _require(session.channel == "converse", "Speech turns require a Converse session")
    _require(not request.task_refs, "Speech-turn records cannot supply task authority")
    try:
        record = SPEECH_TURN_MODELS[request.kind].model_validate(request.payload, strict=True)
    except ValueError as exc:
        raise JournalError("Invalid speech-turn record") from exc
    try:
        _VALIDATORS[request.kind](store, request, record)
    except KeyError:
        raise JournalError("Speech-turn reference does not exist") from None
