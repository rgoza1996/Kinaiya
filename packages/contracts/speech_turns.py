"""Ordered speech-turn records (#744); labels and records grant no permission.

One spoken turn is recorded in this order: the original speech, Decisions'
conversation directive, Converse's result, then Decisions' Agent decision.
Only identities, digests and closed labels are stored, never audio or prose.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.contracts.live_decisions import Conversation

CONTRACT = "speech_turn.v1"
SPEECH_KIND = "conversation.speech"
DIRECTIVE_KIND = "routing.speech_directed"
RESULT_KIND = "converse.speech_result"
AGENT_KIND = "routing.speech_routed"
REFUSAL_KIND = "routing.speech_refused"
SPEECH_TURN_KINDS = frozenset({SPEECH_KIND, DIRECTIVE_KIND, RESULT_KIND, AGENT_KIND, REFUSAL_KIND})

RESPOND = frozenset({"RESPOND_INTERRUPT_USER", "RESPOND_WITHOUT_INTERRUPTING_USER"})
WAITING = frozenset({"WAIT_FOR_NEXT_WINDOW", "WAIT_WITH_BACKCHANNEL"})
SPEECH_SAMPLE_RATE = 16_000
MAX_SPEECH_SAMPLES = 30 * SPEECH_SAMPLE_RATE
MAX_INTEGER = (1 << 53) - 1

Identity = Annotated[str, Field(min_length=1, max_length=128)]
Utterance = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Positive = Annotated[int, Field(ge=1, le=MAX_INTEGER)]
# A closed label, so model prose cannot enter the journal as a "reason".
Reason = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_]{0,119}$")]
Scope = Literal["local_only", "public_synthetic", "private_cloud_authorized"]


class _Closed(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )
    contract: Literal["speech_turn.v1"]


class SpeechTurn(_Closed):
    """An authenticated captured clip, before any inference. The audio is not stored."""

    session_id: Identity
    thread_id: Identity
    epoch: Positive
    utterance_id: Utterance
    audio_format: Literal["pcm_s16le_16000_mono"]
    # Digest of the original submitted WAV, equal to its transcript's audio_sha256.
    audio_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    sample_count: int = Field(ge=1, le=MAX_SPEECH_SAMPLES)
    content_scope: Scope


class SpeechDirective(_Closed):
    """Decisions' first step: conversation timing, plus an optional urgent stop.

    `evidence` states what the model was actually given. A transcript-only model
    is never recorded as having judged the original audio.
    """

    decision_id: Identity
    utterance_id: Utterance
    source_event_id: Identity
    source_sequence: Positive
    source_revision: Positive
    evidence: Literal["original_audio", "original_audio_and_transcript", "transcript"]
    transcript_event_id: Identity | None
    conversation: Conversation
    interrupt_task_id: Identity | None
    interrupt_objective_revision: Positive | None
    reason_code: Reason
    classifier_ms: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def bindings(self):
        if (self.evidence == "original_audio") != (self.transcript_event_id is None):
            raise ValueError("Directive evidence must name exactly the transcript it used")
        if (self.interrupt_task_id is None) != (self.interrupt_objective_revision is None):
            raise ValueError("An urgent interrupt binds one task and its revision")
        if self.interrupt_task_id is not None and self.conversation in WAITING:
            raise ValueError("An unfinished turn cannot interrupt Agent work")
        return self


class SpeechResult(_Closed):
    """What Converse did with one directive, recorded at generation, not playback."""

    directive_event_id: Identity
    utterance_id: Utterance
    outcome: Literal["generated", "skipped", "failed"]
    reply_count: int = Field(ge=0, le=100_000)
    reason_code: Reason

    @model_validator(mode="after")
    def replies(self):
        if self.outcome == "generated" and self.reply_count == 0:
            raise ValueError("A generated result needs its recorded reply")
        if self.outcome == "skipped" and self.reply_count != 0:
            raise ValueError("A skipped result cannot carry a reply")
        return self


class SpeechAgentDecision(_Closed):
    """Decisions' second step: Agent work for the user's own transcribed words."""

    decision_id: Identity
    utterance_id: Utterance
    source_event_id: Identity
    source_sequence: Positive
    source_revision: Positive
    directive_event_id: Identity
    # not_observed: Converse recorded nothing within Decisions' wait.
    converse: Literal["generated", "skipped", "failed", "not_requested", "not_observed"]
    converse_result_event_id: Identity | None
    agent_route: Literal[
        "IGNORE_FOR_IMMEDIATE_ROUTING",
        "STEER_CURRENT_TASK",
        "INTERRUPT_CURRENT_TASK",
        "QUEUE_UNTIL_TASK_DONE",
        "CLARIFY_FIRST",
    ]
    target_task_id: Identity | None
    expected_objective_revision: Positive | None
    # The pending CLARIFY_FIRST decision that this turn answers.
    clarifies_event_id: Identity | None
    # Most restrictive scope of every user turn in the instruction.
    content_scope: Scope
    reason_code: Reason
    classifier_ms: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def bindings(self):
        if (self.converse in {"generated", "skipped", "failed"}) != (
            self.converse_result_event_id is not None
        ):
            raise ValueError("Agent routing must name exactly the Converse result it saw")
        if (self.target_task_id is None) != (self.expected_objective_revision is None):
            raise ValueError("An Agent target and revision are one binding")
        if (
            self.agent_route in {"STEER_CURRENT_TASK", "INTERRUPT_CURRENT_TASK"}
            and self.target_task_id is None
        ):
            raise ValueError("Targeted routing needs its observed task and revision")
        if self.agent_route in {"IGNORE_FOR_IMMEDIATE_ROUTING", "CLARIFY_FIRST"} and (
            self.target_task_id is not None
        ):
            raise ValueError("This route cannot carry an Agent target")
        if (
            self.agent_route == "IGNORE_FOR_IMMEDIATE_ROUTING"
            and self.clarifies_event_id is not None
        ):
            raise ValueError("Ignored speech does not answer a pending request")
        return self


class SpeechRefusal(_Closed):
    """A terminal, visible failure of one step; it never selects a fallback."""

    stage: Literal["directive", "agent"]
    utterance_id: Utterance
    source_event_id: Identity
    source_sequence: Positive
    source_revision: Positive
    directive_event_id: Identity | None
    reason_code: Reason

    @model_validator(mode="after")
    def bindings(self):
        if (self.stage == "agent") != (self.directive_event_id is not None):
            raise ValueError("Only an Agent-stage refusal names its directive")
        return self


SPEECH_TURN_MODELS = {
    SPEECH_KIND: SpeechTurn,
    DIRECTIVE_KIND: SpeechDirective,
    RESULT_KIND: SpeechResult,
    AGENT_KIND: SpeechAgentDecision,
    REFUSAL_KIND: SpeechRefusal,
}
