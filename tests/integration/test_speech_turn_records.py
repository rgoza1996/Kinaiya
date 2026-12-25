"""Ordered speech-turn records (#744) through the actual SQLite journal."""

import pytest

from packages.contracts.models import AppendRequest, SessionRequest
from packages.contracts.speech_turns import (
    AGENT_KIND,
    CONTRACT,
    DIRECTIVE_KIND,
    REFUSAL_KIND,
    RESULT_KIND,
    SPEECH_KIND,
)
from services.session.store import JournalError, Store

SHA = "a" * 64
TEXT = "Please research public weather data."


class Turns:
    def __init__(self, path):
        self.path, self.count = path, 0
        self.store = Store(path)
        self.session = self.store.create_session(SessionRequest(channel="converse"))

    def append(self, kind, payload, causes=(), *, role=None, key=None, **scope):
        self.count += 1
        role = role or (
            "converse" if kind.startswith(("conversation.", "converse.")) else "decisions"
        )
        return self.store.append(
            AppendRequest(
                **(
                    {
                        "session_id": self.session.session_id,
                        "thread_id": self.session.thread_id,
                        "epoch": self.session.epoch,
                    }
                    | scope
                ),
                kind=kind,
                payload=payload,
                causes=list(causes),
                idempotency_key=key or f"public-{self.count}",
            ),
            role,
        )

    def speech(self, utterance="one", **changes):
        return self.append(
            SPEECH_KIND,
            {
                "contract": CONTRACT,
                "session_id": self.session.session_id,
                "thread_id": self.session.thread_id,
                "epoch": self.session.epoch,
                "utterance_id": utterance,
                "audio_format": "pcm_s16le_16000_mono",
                "audio_sha256": SHA,
                "sample_count": 16000,
                "content_scope": "local_only",
            }
            | changes,
        )

    def window(self, utterance="one", text=TEXT, *, role="converse", **changes):
        return self.append(
            "conversation.window",
            {
                "session_id": self.session.session_id,
                "thread_id": self.session.thread_id,
                "epoch": self.session.epoch,
                "utterance_id": utterance,
                "window_index": 0,
                "revision": 1,
                "text": text,
                "start_ms": 0,
                "end_ms": 1000,
                "user_speaking": False,
                "capture_ended": True,
                "audio_sha256": SHA,
                "content_scope": "local_only",
            }
            | changes,
            role=role,
        )

    def direct(self, source, conversation="RESPOND_WITHOUT_INTERRUPTING_USER", **changes):
        transcript = changes.pop("transcript", None)
        causes = changes.pop("causes", None)
        if source.kind == "conversation.window":
            evidence, transcript_id = "transcript", source.event_id
        elif transcript is not None:
            evidence, transcript_id = "original_audio_and_transcript", transcript.event_id
        else:
            evidence, transcript_id = "original_audio", None
        payload = {
            "contract": CONTRACT,
            "decision_id": f"directive-{self.count}",
            "utterance_id": source.payload["utterance_id"],
            "source_event_id": source.event_id,
            "source_sequence": source.sequence,
            "source_revision": source.payload.get("revision", 1),
            "evidence": evidence,
            "transcript_event_id": transcript_id,
            "conversation": conversation,
            "interrupt_task_id": None,
            "interrupt_objective_revision": None,
            "reason_code": "classified",
            "classifier_ms": 1.5,
        } | changes
        if causes is None:
            causes = [source.event_id] + ([transcript.event_id] if transcript else [])
        return self.append(DIRECTIVE_KIND, payload, causes)

    def reply(self, directive, kind="full", **changes):
        source_id = directive.payload["source_event_id"]
        return self.append(
            "conversation.converse",
            {
                "text": "A public reply.",
                "final": True,
                "window_utterance_id": directive.payload["utterance_id"],
                "speech_directive_id": directive.event_id,
                "speech_reply": kind,
            }
            | changes,
            [source_id],
        )

    def result(self, directive, outcome="generated", count=None):
        return self.append(
            RESULT_KIND,
            {
                "contract": CONTRACT,
                "directive_event_id": directive.event_id,
                "utterance_id": directive.payload["utterance_id"],
                "outcome": outcome,
                "reply_count": int(outcome == "generated") if count is None else count,
                "reason_code": "public",
            },
            [directive.event_id],
        )

    def route(self, window, directive, result=None, route="QUEUE_UNTIL_TASK_DONE", **changes):
        clarifies = changes.pop("clarifies", None)
        causes = [window.event_id, directive.event_id]
        causes += [entry.event_id for entry in (result, clarifies) if entry is not None]
        ignored = directive.payload["conversation"] == "IGNORE"
        return self.append(
            AGENT_KIND,
            {
                "contract": CONTRACT,
                "decision_id": f"agent-{self.count}",
                "utterance_id": window.payload["utterance_id"],
                "source_event_id": window.event_id,
                "source_sequence": window.sequence,
                "source_revision": window.payload["revision"],
                "directive_event_id": directive.event_id,
                "converse": result.payload["outcome"]
                if result
                else "not_requested"
                if ignored
                else "not_observed",
                "converse_result_event_id": result.event_id if result else None,
                "agent_route": route,
                "target_task_id": None,
                "expected_objective_revision": None,
                "clarifies_event_id": clarifies.event_id if clarifies else None,
                "content_scope": window.payload["content_scope"],
                "reason_code": "classified",
                "classifier_ms": 2.0,
            }
            | changes,
            causes,
        )

    def refuse(self, source, directive=None, **changes):
        return self.append(
            REFUSAL_KIND,
            {
                "contract": CONTRACT,
                "stage": "agent" if directive else "directive",
                "utterance_id": source.payload["utterance_id"],
                "source_event_id": source.event_id,
                "source_sequence": source.sequence,
                "source_revision": source.payload.get("revision", 1),
                "directive_event_id": directive.event_id if directive else None,
                "reason_code": "provider_unavailable",
            }
            | changes,
            [source.event_id] + ([directive.event_id] if directive else []),
        )

    def legacy(self, window):
        return self.append(
            "routing.window_decided",
            {
                "source_event_id": window.event_id,
                "source_sequence": window.sequence,
                "source_revision": window.payload["revision"],
                "conversation": "IGNORE",
                "agent_route": "IGNORE_FOR_IMMEDIATE_ROUTING",
            },
            [window.event_id],
        )

    def legacy_status(self, window):
        return self.append(
            "routing.window_status",
            {"source_event_id": window.event_id, "phase": "busy", "reason": "public"},
            [window.event_id],
        )


@pytest.fixture
def turns(tmp_path):
    value = Turns(tmp_path / "turns.sqlite")
    yield value
    value.store.close()


def refused(match):
    return pytest.raises(JournalError, match=match)


def generated(turns, utterance="one", **window):
    """A clip that Converse has answered, ready for its Agent decision."""
    speech = turns.speech(
        utterance,
        **({"content_scope": window["content_scope"]} if "content_scope" in window else {}),
    )
    directive = turns.direct(speech)
    transcript = turns.window(utterance, **window)
    turns.reply(directive)
    return transcript, directive, turns.result(directive)


def test_audio_first_turn_records_its_full_order_and_survives_restart(turns):
    speech = turns.speech()
    directive = turns.direct(speech)  # No transcript exists yet.
    window = turns.window()
    reply = turns.reply(directive)
    result = turns.result(directive)
    routed = turns.route(window, directive, result)
    order = [speech, directive, window, reply, result, routed]
    assert [e.sequence for e in order] == sorted(e.sequence for e in order)
    assert speech.origin == "authenticated-user"
    turns.store.close()
    turns.store = Store(turns.path)
    assert turns.store.entry(routed.event_id) == routed
    with refused("already have their Agent decision"):
        turns.route(window, directive, result)


def test_exact_replay_returns_the_original_after_later_records(turns):
    payload = {
        "contract": CONTRACT,
        "session_id": turns.session.session_id,
        "thread_id": turns.session.thread_id,
        "epoch": turns.session.epoch,
        "utterance_id": "one",
        "audio_format": "pcm_s16le_16000_mono",
        "audio_sha256": SHA,
        "sample_count": 1,
        "content_scope": "local_only",
    }
    speech = turns.append(SPEECH_KIND, payload, key="speech")
    turns.direct(speech)
    turns.window()
    assert turns.append(SPEECH_KIND, payload, key="speech") == speech
    with refused("Idempotency key reused"):
        turns.append(SPEECH_KIND, payload | {"sample_count": 2}, key="speech")
    with refused("already has its original speech"):
        turns.append(SPEECH_KIND, payload, key="second")


@pytest.mark.parametrize(
    "conversation,allowed",
    [
        ("IGNORE", None),
        ("WAIT_FOR_NEXT_WINDOW", None),
        ("WAIT_WITH_BACKCHANNEL", "backchannel"),
        ("RESPOND_INTERRUPT_USER", "full"),
        ("RESPOND_WITHOUT_INTERRUPTING_USER", "full"),
    ],
)
def test_converse_can_only_do_what_the_directive_allows(turns, conversation, allowed):
    directive = turns.direct(turns.speech(), conversation)
    for kind in ("full", "backchannel"):
        if kind != allowed:
            with refused("does not allow this reply"):
                turns.reply(directive, kind)
    if allowed:
        turns.reply(directive, allowed)
        turns.result(directive)
        with refused("already has its final result"):
            turns.reply(directive, allowed)
        with refused("already has a result"):
            turns.result(directive)
    else:
        with refused("did not ask Converse"):
            turns.result(directive, "skipped")


def test_a_reply_cannot_bypass_or_borrow_a_directive(turns):
    speech = turns.speech()
    window = turns.window()
    plain = {"text": "Public", "final": True}
    for payload, causes in (
        (plain, [speech.event_id]),
        (plain, [window.event_id]),
        (plain | {"window_utterance_id": "one"}, []),
    ):
        with refused("requires its directive"):
            turns.append("conversation.converse", payload, causes)
    directive = turns.direct(speech)
    turns.speech("two")
    with refused("own speech"):
        turns.reply(directive, window_utterance_id="two")
    for reference in (speech.event_id, "missing", 7):
        with pytest.raises(JournalError):
            turns.reply(directive, speech_directive_id=reference)


def test_result_must_match_the_replies_actually_recorded(turns):
    directive = turns.direct(turns.speech())
    with refused("does not match"):
        turns.result(directive)
    turns.reply(directive)
    turns.reply(directive)
    for outcome, count in (("generated", 1), ("skipped", 0), ("failed", 0)):
        with refused("does not match"):
            turns.result(directive, outcome, count)
    turns.result(directive, "failed", 2)  # A partial reply is still visible.


@pytest.mark.parametrize("outcome", ["skipped", "failed", None])
def test_agent_routing_continues_without_a_reply_and_says_why(turns, outcome):
    directive = turns.direct(turns.speech())
    window = turns.window()
    result = turns.result(directive, outcome) if outcome else None
    if result:
        with refused("what Converse actually did"):
            turns.route(window, directive)
    assert turns.route(window, directive, result).payload["converse"] == outcome or (
        outcome is None
    )


@pytest.mark.parametrize("conversation", ["WAIT_FOR_NEXT_WINDOW", "WAIT_WITH_BACKCHANNEL"])
def test_unfinished_turn_never_routes_agent_work(turns, conversation):
    directive = turns.direct(turns.speech(), conversation)
    with refused("unfinished turn"):
        turns.route(turns.window(), directive)


def test_ignored_speech_routes_without_converse_once_the_user_stops(turns):
    speaking = turns.window(user_speaking=True, capture_ended=False)
    directive = turns.direct(speaking, "IGNORE")
    with refused("stops speaking"):
        turns.route(speaking, directive)
    quiet = turns.window(window_index=1, capture_ended=False)
    turns.route(quiet, directive)


def test_rolling_utterance_routes_each_new_request_but_never_the_same_words(turns):
    first = turns.window(capture_ended=False)
    turns.route(first, turns.direct(first, "IGNORE"))
    same = turns.window(window_index=1, capture_ended=False)
    with refused("already have their Agent decision"):
        turns.route(same, turns.direct(same, "IGNORE"))
    more = turns.window(window_index=2, text=TEXT + " Also rainfall.", capture_ended=False)
    directive = turns.direct(more, "IGNORE")
    turns.window(window_index=3, text=TEXT + " No, snow.", capture_ended=False)
    with refused("current transcript"):
        turns.route(more, directive)


def test_agent_routing_requires_the_directive_for_the_same_words(turns):
    first = turns.window(capture_ended=False)
    directive = turns.direct(first, "IGNORE")
    second = turns.window(window_index=1, text="Different words.", capture_ended=False)
    with refused("same words"):
        turns.route(second, directive)
    other = turns.direct(turns.speech("two"), "IGNORE")
    with refused("same words"):
        turns.route(second, other)


@pytest.mark.parametrize("text", ["", "  "])
def test_agent_routing_without_a_transcript_is_refused_visibly(turns, text):
    speech = turns.speech()
    directive = turns.direct(speech)
    with refused("needs the current transcript"):
        turns.route(turns.window(text=text), directive)
    turns.refuse(speech, directive, reason_code="transcript_unavailable")
    with refused("already has its Agent decision or refusal"):
        turns.refuse(speech, directive)


def test_urgent_interrupt_is_bound_and_not_repeated_by_the_second_step(turns):
    target = {"interrupt_task_id": "task", "interrupt_objective_revision": 3}
    with refused("Invalid speech-turn"):
        turns.direct(turns.speech("wait"), "WAIT_FOR_NEXT_WINDOW", **target)
    directive = turns.direct(turns.speech(), "IGNORE", **target)
    window = turns.window()
    interrupt = {"target_task_id": "task", "expected_objective_revision": 3}
    with refused("already interrupted"):
        turns.route(window, directive, route="INTERRUPT_CURRENT_TASK", **interrupt)
    turns.route(window, directive)  # "Stop that and do this instead."


def test_clarification_waits_for_the_next_turn_and_is_answered_once(turns):
    asked = turns.route(*generated(turns), route="CLARIFY_FIRST")
    answer = generated(turns, "two", text="For Nevada.")
    turns.route(*answer, clarifies=asked)
    with refused("no matching request"):
        turns.route(*generated(turns, "three", text="And Utah."), clarifies=asked)


def test_changing_the_subject_drops_the_pending_request(turns):
    asked = turns.route(*generated(turns), route="CLARIFY_FIRST")
    turns.route(*generated(turns, "two", text="Hello."), route="IGNORE_FOR_IMMEDIATE_ROUTING")
    with refused("no matching request"):
        turns.route(*generated(turns, "three", text="For Nevada."), clarifies=asked)


def test_clarified_work_keeps_the_most_restrictive_scope(turns):
    asked = turns.route(*generated(turns), route="CLARIFY_FIRST")
    answer = generated(turns, "two", text="For Nevada.", content_scope="public_synthetic")
    with refused("most restrictive scope"):
        turns.route(*answer, clarifies=asked)
    routed = turns.route(*answer, clarifies=asked, content_scope="local_only")
    assert routed.payload["content_scope"] == "local_only"


def test_refusal_is_terminal_and_never_falls_back_to_combined_routing(turns):
    speech = turns.speech()
    turns.refuse(speech)
    with refused("directive or refusal"):
        turns.direct(speech)
    window = turns.window("rolling", capture_ended=False)
    turns.refuse(window)
    with refused("cannot claim an ordered"):
        turns.legacy(window)
    turns.legacy_status(window)  # A visible status routes nothing.
    assert turns.store.pending_windows() == []


def test_refusing_old_words_leaves_the_new_words_answerable(turns):
    old = turns.window("rolling", "Research weather.", capture_ended=False)
    directive = turns.direct(old)
    new = turns.window("rolling", "Research rainfall.", window_index=1, capture_ended=False)
    turns.refuse(new, directive)  # The refusal cites the words that replaced them.
    turns.direct(new)


def test_combined_and_ordered_routing_cannot_share_an_utterance(turns):
    captured = turns.speech() and turns.window()
    with refused("cannot claim an ordered"):
        turns.legacy(captured)
    with refused("from its original"):
        turns.direct(captured)
    legacy = turns.window("legacy", capture_ended=False)
    assert turns.store.pending_windows() == [legacy]
    turns.legacy(legacy)
    later = turns.window("legacy", window_index=1, capture_ended=False)
    with refused("already has combined"):
        turns.direct(later)
    with refused("already has its original speech or transcript"):
        turns.speech("legacy")
    # The unchanged legacy path still accepts an unowned utterance's reply.
    turns.append(
        "conversation.converse",
        {"text": "Public", "final": True, "window_utterance_id": "legacy"},
        [legacy.event_id],
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"audio_sha256": "b" * 64},
        {"audio_sha256": None},
        {"content_scope": "public_synthetic"},
        {"capture_ended": False},
        {"window_index": 1},
        {"role": "owner"},
    ],
)
def test_captured_transcript_must_match_the_original_audio(turns, changes):
    turns.speech()
    with refused("does not match its original"):
        turns.window(**changes)
    turns.window()
    with refused("does not match its original"):
        turns.window(revision=2, text="Rewritten words.")


@pytest.mark.parametrize(
    "changes",
    [
        {"evidence": "original_audio_and_transcript"},
        {"evidence": "transcript"},
        {"conversation": "REPLY"},
        {"reason_code": "The user said something private"},
        {"interrupt_task_id": "task"},
        {"source_sequence": 999},
        {"source_revision": 2},
        {"utterance_id": "other"},
        {"contract": "speech_turn.v2"},
        {"permission": True},
        {"causes": []},
    ],
)
def test_forged_or_malformed_directives_are_refused(turns, changes):
    with pytest.raises(JournalError):
        turns.direct(turns.speech(), **changes)


def test_directive_may_use_the_current_transcript_but_not_another(turns):
    speech = turns.speech()
    other = turns.window("other", capture_ended=False)
    with refused("current transcript"):
        turns.direct(speech, transcript=other)
    turns.direct(speech, transcript=turns.window())


def test_window_directive_cannot_claim_it_heard_the_audio(turns):
    window = turns.window(capture_ended=False)
    with pytest.raises(JournalError):
        turns.direct(window, evidence="original_audio", transcript_event_id=None)


def test_records_are_fenced_by_writer_session_and_epoch(turns):
    speech = turns.speech()
    for kind, role in (
        (SPEECH_KIND, "owner"),
        (DIRECTIVE_KIND, "converse"),
        (RESULT_KIND, "decisions"),
        (AGENT_KIND, "agent"),
        (REFUSAL_KIND, "converse"),
    ):
        with pytest.raises(PermissionError):
            turns.append(kind, {}, role=role)
    other = Turns(turns.path)
    try:
        with refused("outside"):
            other.direct(speech)
    finally:
        other.store.close()
    agent = turns.store.create_session(SessionRequest(channel="agent"))
    with refused("require a Converse session"):
        turns.append(
            SPEECH_KIND,
            speech.payload,
            session_id=agent.session_id,
            thread_id=agent.thread_id,
            epoch=agent.epoch,
        )


def test_captured_speech_must_name_its_own_conversation(turns):
    for changes in ({"session_id": "other"}, {"thread_id": "other"}, {"epoch": 2}):
        with refused("wrong conversation scope"):
            turns.speech(**changes)


def test_ignored_speech_cannot_claim_converse_was_involved(turns):
    directive = turns.direct(turns.speech(), "IGNORE")
    with refused("did not involve Converse"):
        turns.route(turns.window(), directive, converse="not_observed")


def test_agent_routing_cites_every_record_it_used(turns):
    window, directive, result = generated(turns)
    payload = turns.route(window, directive, result).payload
    fresh = generated(turns, "two", text="Other public words.")
    payload = payload | {
        "utterance_id": "two",
        "source_event_id": fresh[0].event_id,
        "source_sequence": fresh[0].sequence,
        "directive_event_id": fresh[1].event_id,
        "converse_result_event_id": fresh[2].event_id,
    }
    with refused("exactly the records"):
        turns.append(AGENT_KIND, payload, [fresh[0].event_id, fresh[1].event_id])


@pytest.mark.parametrize("at_transcript", [True, False])
def test_agent_refusal_is_terminal_for_its_directive(turns, at_transcript):
    speech = turns.speech()
    directive = turns.direct(speech, "IGNORE")
    window = turns.window()
    turns.refuse(window if at_transcript else speech, directive)
    with refused("already refused"):
        turns.route(window, directive)


def test_refusals_bind_their_own_undecided_speech(turns):
    speech = turns.speech()
    window = turns.window()
    with refused("refused at its original"):
        turns.refuse(window)
    refusal = turns.refuse(speech)
    with refused("directive or refusal"):
        turns.refuse(speech)
    other = turns.speech("two")
    payload = refusal.payload | {
        "utterance_id": "two",
        "source_event_id": other.event_id,
        "source_sequence": other.sequence,
    }
    with refused("must cite its speech"):
        turns.append(REFUSAL_KIND, payload, [])
    directive = turns.direct(other)
    with refused("directive or refusal"):
        turns.refuse(other)
    with refused("speech and directive"):
        turns.refuse(speech, directive)


def test_records_cannot_supply_task_authority(turns):
    speech = turns.speech()
    with refused("task authority"):
        turns.store.append(
            AppendRequest(
                session_id=turns.session.session_id,
                thread_id=turns.session.thread_id,
                epoch=turns.session.epoch,
                kind=SPEECH_KIND,
                payload=speech.payload | {"utterance_id": "two"},
                task_refs=["task"],
                idempotency_key="public-task",
            ),
            "converse",
        )


def test_ownership_lookups_use_their_indexes(turns):
    queries = []
    turns.store.db.set_trace_callback(queries.append)
    turns.route(*generated(turns))
    turns.store.pending_windows()
    turns.store.db.set_trace_callback(None)
    indexes = {
        "entries_speech_utterance": "kind IN ('conversation.speech'",
        "entries_speech_directed": "kind='routing.speech_directed' AND",
        "entries_speech_result": "kind='converse.speech_result'",
        "entries_speech_routed": "kind='routing.speech_routed'",
        "entries_speech_refused": "kind='routing.speech_refused'",
        "entries_speech_reply": "speech_directive_id')=",
    }
    for index, fragment in indexes.items():
        selected = [
            q for q in queries if q.lstrip().startswith(("SELECT", "WITH")) and fragment in q
        ]
        assert selected, index
        for query in selected:
            plan = " ".join(
                row["detail"] for row in turns.store.db.execute("EXPLAIN QUERY PLAN " + query)
            )
            assert index in plan, (index, plan)
