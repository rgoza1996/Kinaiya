# ADR0113: pair owner devices with a one-time code

Tracks [#763](https://github.com/rgoza1996/Kinaiya/issues/763); part of [#263](https://github.com/rgoza1996/Kinaiya/issues/263) item 4. Extends the device credentials of [#500](https://github.com/rgoza1996/Kinaiya/issues/500) and the browser pairing of [#740](https://github.com/rgoza1996/Kinaiya/issues/740). This is separate from the scoped companion pairing in [ADR0045](0045-scoped-companion-control.md): it signs in the **owner** app and grants full owner authority.

## Decision

A new device signs in once with a short code and then keeps its own revocable credential. The host's owner token never reaches it.

1. **Issue.** A signed-in owner app (**Pair or manage devices**) or `kinaiya pair` on the host creates a code such as `ABCD-2345`: 8 characters from a 31-character alphabet (about 39 random bits). It works once, for 5 minutes. A new code replaces the previous one.
2. **Redeem.** The device sends the code to the Session service and receives a device credential (`kny_refr_…`) and an 8-hour session (`kny_sess_…`).
3. **Renew.** On later launches, and after 7 hours of use, the app exchanges the device credential for a new session. Each use extends the credential to 30 days from then.
4. **Revoke.** Any owner session can list and revoke devices. **Sign out this device** revokes and deletes its own credential. Rotating the owner credential revokes every device, session and pending code.

A manually entered owner token still works. After it connects, the app uses that authority to pair itself, so the token is needed only once and is never stored.

## Session API

Contracts are in `packages/contracts/owner_devices.py`. Bodies are strict JSON with `schema_version: "1.0"`, and responses are `no-store`.

| Route | Authority | Result |
| --- | --- | --- |
| `POST /v1/owner/pairings` | Owner | `pairing_code`, `expires_at` |
| `POST /v1/owner/pairings/redeem` | The code; a bearer is refused | Device credential and first session |
| `POST /v1/owner/devices/renew` | The device credential; a bearer is refused | A new session |
| `GET /v1/owner/devices` | Owner | Active devices, including paired browsers |
| `POST /v1/owner/devices/{device_id}/revoke` | Owner | Remaining devices; idempotent |

Refusals carry a `code`. `LocalSignInDenied`, `LocalSignInExpired` and `LocalSignInStale` mean pair again. `StorageUnavailable` (503) means retry; the device keeps its credential.

## Security boundaries

- **Guessing.** Five wrong attempts retire the code. The count is written before the refusal is sent, so a host restart does not reset it. Someone who can reach the port can use up a pending code this way, which costs the owner a new code.
- **Transport.** The routes share the companion rules: permitted origins only, a 16 KiB body limit, and HTTPS except between loopback addresses. The client refuses redirects and sends the saved credential only to the Session address that issued it. Editing an address requires a new code.
- **Host storage.** Codes, device credentials and sessions are stored as SHA-256 digests in 0600 files. A short code's digest could be searched offline, but anyone who can read it can also read `service-tokens.json` beside it.
- **Session lifetime.** Sessions issued here are bound to the device record, not to the web host's generation, so restarting `kinaiya web` does not sign phones out. Every authentication checks that the device is still active. Browser sessions are now bound to both.
- **Device storage.** Android encrypts the credential with a Keystore AES-GCM key in a file excluded from backup. iOS uses a Keychain item available only while that device is unlocked. If storage fails, the app revokes the new device and reports that it was not paired. The loopback web page keeps its credential in IndexedDB, as before.
- **Authority.** A paired device is an owner. It can approve Agent work and pair or revoke other devices. After losing one, revoke it and check the list for devices you do not recognize.

## Limits

- Pairing does not make a host reachable. Services still bind to loopback, so a phone needs an HTTPS route to them or a development port forward (`adb reverse`). See [#550](https://github.com/rgoza1996/Kinaiya/issues/550).
- The inference-disclosure choice is not saved. It starts at local-only on every launch.
- iOS keeps Keychain items when an app is deleted. Sign out before uninstalling, or revoke the device.
- There is no QR scanning.

## Verification

- `tests/integration/test_owner_device_pairing.py` covers the real Session app and credential files: single use, expiry, guessing, concurrent redemption, revocation, rotation, web restarts, wrong authority, origin and transport, and damaged storage.
- `apps/kinaiya_flutter/test/device_pairing_test.dart` covers the client, storage failures, renewal and the UI.
- `apps/kinaiya_flutter/web/credential_bridge.test.js` covers slow and unresponsive browser storage ([#764](https://github.com/rgoza1996/Kinaiya/issues/764)).

Keystore and Keychain behavior on physical devices is not yet verified.
