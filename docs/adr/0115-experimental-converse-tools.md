# ADR 0115: Experimental Converse tool calls

Converse was scoped to dialogue only because small models handled tool calls
badly. This adds an owner switch, off by default, that lets the Converse model
call a few read-only tools while it replies.

## Boundary

Converse still grants no permission and does no work. Files, network, shell,
approvals and task completion stay with Agent. Decisions still routes work.

| Tool | Returns |
| --- | --- |
| `get_current_time` | Date, time and offset, for the host or a named IANA time zone |
| `search_conversation` | Up to five short excerpts from earlier in the same conversation |

A tool belongs here only if it is read-only, bounded and needs no approval. A
model cannot add tools or name one outside this list.

## Behavior

- **Turning it on:** Options → Models, or `POST /v1/converse/options/tools` with
  `enabled` and `expected_revision` (owner only). `GET` returns `enabled`,
  `revision`, `model_supported` and `tools`. The choice is stored in
  `converse-tools.json` and applies from the next reply. A missing or damaged
  choice means off.
- **Off:** requests are unchanged, and tool output from a model is still refused.
- **Limits:** two rounds of at most four calls, 4 KiB of arguments per call. After
  the second round the model must answer; if it asks again, the reply fails.
- **Speech:** only text is spoken. Tool requests and results never reach
  text-to-speech or the transcript.
- **Context:** tool definitions and results are part of the exact prompt count. A
  result that does not fit is not sent.
- **Privacy:** a search uses the reply's own history rules, so it cannot show a
  cloud model anything it was not already allowed to see. The reply takes the
  most restrictive scope of what was searched. With a cloud model, the host's
  local time and offset are disclosed when the model asks for the time.
- **Interruption:** turning Converse off, a new session epoch or an interruption
  stops the loop before the next request.
- **Evidence:** each call adds a `converse.tool_call` record with the tool name and
  `completed`, `refused` or `failed`. It holds no arguments or results.

## Supported connections

The OpenAI-compatible adapters (`measured_chat`, `compatible`) and the Meta
Responses adapter can offer tools. Whether a given model uses them well is up to
the model. LM Studio's native protocol, managed local workers and the buffered
realtime audio adapter do not offer tools yet; they reply as before, and the app
says the connection cannot use tools.

OpenRouter text for Converse is separately blocked by #767.
