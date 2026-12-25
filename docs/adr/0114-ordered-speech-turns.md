# ADR 0114: Ordered speech-turn records

Status: records and Session rules only ([#744](https://github.com/rgoza1996/Kinaiya/issues/744)).
No service writes or reads these records yet, so spoken turns behave as before.

## Problem

Decisions answers "should Converse reply?" and "should Agent work?" in one
`routing.window_decided` record. Agent work starts while Converse is still
generating, so routing cannot consider the reply. Decisions also sees only a
transcript, and nothing records that Converse finished, skipped or failed.

## Decision

`speech_turn.v1` splits a turn into ordered records. The Session journal enforces
the order inside the append transaction, not the prompts or the callers.

| Record | Writer | Meaning |
| --- | --- | --- |
| `conversation.speech` | Converse | An authenticated captured clip: digest, length and scope, before inference |
| `routing.speech_directed` | Decisions | One of five conversation timings, what evidence was used, and an optional urgent stop |
| `converse.speech_result` | Converse | Reply `generated`, `skipped` or `failed`, recorded at generation, not playback |
| `routing.speech_routed` | Decisions | Agent route for the user's transcribed words, or `CLARIFY_FIRST` |
| `routing.speech_refused` | Decisions | A terminal, visible failure of either Decisions step |

Rolling Windows has no captured clip. Its directive binds `conversation.window` instead.

### Rules the Session enforces

- A reply to an ordered turn names its directive in `speech_directive_id`, with
  `speech_reply` set to `full` or `backchannel` as the directive allows.
- Agent routing needs the current, non-empty transcript and the directive for
  the same words. After a reply directive it must state what Converse recorded,
  or `not_observed` if nothing was recorded yet. The wait limit belongs to Decisions.
- A waiting directive never routes Agent work. Ignored rolling speech routes only
  after the user stops speaking.
- The same words in one utterance get one Agent decision. A rolling utterance may
  hold several requests while Converse stays quiet, so new words may be routed.
  A captured clip has one final transcript, and so one decision.
- An urgent stop belongs to the directive. The second step cannot repeat it for
  the same task.
- `clarifies_event_id` must name the newest Agent decision, and that decision must
  be `CLARIFY_FIRST`. Any other decision in between drops the pending request.
- The most restrictive scope of the user turns involved is kept.
- An utterance uses either this flow or the combined 1.0/2.0 routing. A refusal
  also claims it, so a failed step cannot fall back to the older router.

`evidence` says whether the model received the original audio, a transcript or
both. The journal cannot prove what a provider processed. Decisions must set this
from the request it actually sent.

## Privacy and authority

Records hold identities, digests and closed labels. They hold no audio and no
model prose: `reason_code` accepts only a short lowercase label. The audio stays
in Converse's memory. A record is not permission. Dispatch must still recheck
the current task, scope and grants.

## Compatibility

The five schemas are additive and separately pinned. Contracts 1.0 and 2.0 are
unchanged. New partial indexes are created when the database is next opened. An
older build can open that database, but does not enforce these rules.

## Running it

`streaming_windows.ordered_turns: true` in the host configuration turns on the
two-step flow for spoken windows. It is off by default and refuses to start with
an external Agent. Both Decisions steps currently judge the transcript.

1. Decisions asks its unchanged classifier and uses only the reply timing, plus a
   clear stop of a running task.
2. Converse replies, or skips, and records the result. Generation counts as
   finished before playback, so listening to a long reply does not delay Agent.
3. Decisions asks again with Converse's reply in context and uses only the Agent
   answer. With no reply the request is identical and reuses the first answer.

Decisions waits up to ten seconds for Converse's result, then continues and says
`not_observed`. If the user changes their words first, the old turn is refused
and the new words get their own. A failed first step is shown as a window error
and blocks both Converse and Agent for that turn.

## Not included

`conversation.speech`, audio delivery to Decisions, clarification and
acknowledgments are later #744 increments.
