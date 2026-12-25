# ADR 0116: OpenRouter text for Converse

Issue: #767. The owner chose to allow OpenRouter for Converse without an exact
token count. ADR 0111's rule still holds for every other text connection.

## Decision

A `compatible` profile works for Converse text when its address is exactly
`https://openrouter.ai/api/v1`, cloud access is allowed and a key is set. This
covers saved provider profiles and the host configuration. Other compatible
endpoints stay refused, and Agent still requires an exact count (#754).

OpenRouter cannot count a prompt before generating, so:

- **Nothing is estimated or dropped.** Converse sends the whole qualified
  history, the same way buffered native audio does (ADR 0112).
- **OpenRouter may not trim it.** Every request sends
  `plugins: [{"id": "context-compression", "enabled": false}]`. OpenRouter
  otherwise removes the middle of long prompts for models with small contexts.
- **A conversation that is too long is refused by OpenRouter.** The app says so.
  Later turns fail too until a new conversation starts or a larger model is used.
- **Usage display:** context use is not shown, because nothing was measured.
- **Memory recall is not added,** because it needs a count to prove it fits.

## Behavior

- **Disclosure** is unchanged: each message must be allowed to leave the host.
  Which companies OpenRouter may use, and whether they may keep data, follow the
  owner's OpenRouter account settings. Kinaiya does not send a preference.
- **Reasoning:** a saved profile without a choice uses `none`, for quick replies. A
  model that requires reasoning refuses that; choose another level in Models.
- **Errors:** the reply path reports fixed error names for a long conversation,
  rejected key, missing credit, unavailable model and rate limit. OpenRouter's own
  text is never shown or stored. There is no retry, and no fallback model.
- **Tools:** the experimental switch (ADR 0115) works here. Whether a model can use
  tools depends on the model.

## Preset

The app sets this up in two steps under Models or Providers: paste a key, pick a
model. The address and cloud permission of the profile are filled in.

- **Model list:** `POST /v1/providers/openrouter/models` (owner only) names one saved
  key by `{"credential": {"id", "generation"}}`. The host asks OpenRouter's
  `/models/user` for the models that account may use, which also checks the key. The
  address is fixed, no ambient proxy receives the key, and the reply is reduced to
  bounded names, sizes, prices and tool support. It saves and selects nothing.
- **Result:** `status` is `ok`, `key_rejected`, `forbidden`, `rate_limited`,
  `unreachable` or `unavailable`. OpenRouter's own text is not passed on.
- **Own key and profiles:** the preset uses the credential `openrouter-chat` and the
  profiles `openrouter-chat` to `openrouter-chat-9`, so it cannot disturb OpenRouter
  speech. Saving a profile retires its previous version, so the profile Converse uses
  is never rewritten: a failed switch leaves the current model working.
- **Reasoning:** `none`, or the model's own default when it refuses `none`.
- **Privacy setting:** never changed by the preset. If it is local only, the panel
  says that nothing will be sent and links to the setting.

## Proof limits

Tests use synthetic HTTP. The compression setting and the model list format were checked against OpenRouter's
published documentation and its official SDK, version 1.5.288. No request has been
sent to the real service.
