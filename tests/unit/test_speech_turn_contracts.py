"""Additive #744 speech-turn contracts keep every earlier schema byte."""

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from packages.contracts.speech_turns import (
    SPEECH_TURN_KINDS,
    SPEECH_TURN_MODELS,
    SpeechAgentDecision,
    SpeechTurn,
)


def test_exact_five_additive_exports_match_models_and_have_their_own_byte_pin():
    root = Path(__file__).resolve().parents[2] / "packages/contracts/schemas"
    paths = sorted(root / f"{model.__name__}.json" for model in SPEECH_TURN_MODELS.values())
    raw = b"".join(path.name.encode() + b"\0" + path.read_bytes() + b"\0" for path in paths)
    assert len(paths) == 5 and set(SPEECH_TURN_MODELS) == SPEECH_TURN_KINDS
    assert (
        hashlib.sha256(raw).hexdigest()
        == "3c3455ac1774574b30b5bffda4cdf4b09d804ce5387a6abc3892d05bc87c4eea"
    )
    for path, model in zip(
        paths, sorted(SPEECH_TURN_MODELS.values(), key=lambda m: m.__name__), strict=True
    ):
        assert json.loads(path.read_text()) == model.model_json_schema()


def test_every_field_is_required_and_no_record_has_a_free_text_field():
    for model in SPEECH_TURN_MODELS.values():
        assert all(field.is_required() for field in model.model_fields.values())
        assert not {"text", "transcript", "audio", "instruction"} & set(model.model_fields)


@pytest.mark.parametrize("samples", [0, 480_001, 1.0, True])
def test_captured_speech_is_bounded_to_the_native_clip(samples):
    wire = {
        "contract": "speech_turn.v1",
        "session_id": "public",
        "thread_id": "public",
        "epoch": 1,
        "utterance_id": "public",
        "audio_format": "pcm_s16le_16000_mono",
        "audio_sha256": "a" * 64,
        "sample_count": 480_000,
        "content_scope": "local_only",
    }
    SpeechTurn.model_validate(wire)
    with pytest.raises(ValidationError):
        SpeechTurn.model_validate(wire | {"sample_count": samples})


TARGET = {"target_task_id": "task", "expected_objective_revision": 1}


@pytest.mark.parametrize(
    "changes",
    [
        {"agent_route": "STEER_CURRENT_TASK"},
        {"agent_route": "INTERRUPT_CURRENT_TASK"},
        {"agent_route": "CLARIFY_FIRST"} | TARGET,
        {"agent_route": "IGNORE_FOR_IMMEDIATE_ROUTING"} | TARGET,
        {"agent_route": "IGNORE_FOR_IMMEDIATE_ROUTING", "clarifies_event_id": "pending"},
        {"target_task_id": "task"},
        {"converse": "generated"},
        {"converse_result_event_id": "result"},
        {"classifier_ms": float("nan")},
    ],
)
def test_agent_decision_bindings_are_complete(changes):
    wire = {
        "contract": "speech_turn.v1",
        "decision_id": "public",
        "utterance_id": "public",
        "source_event_id": "public",
        "source_sequence": 1,
        "source_revision": 1,
        "directive_event_id": "public",
        "converse": "not_requested",
        "converse_result_event_id": None,
        "agent_route": "QUEUE_UNTIL_TASK_DONE",
        "target_task_id": None,
        "expected_objective_revision": None,
        "clarifies_event_id": None,
        "content_scope": "local_only",
        "reason_code": "classified",
        "classifier_ms": 1.0,
    }
    SpeechAgentDecision.model_validate(wire)
    with pytest.raises(ValidationError):
        SpeechAgentDecision.model_validate(wire | changes)
