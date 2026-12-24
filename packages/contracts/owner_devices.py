"""Owner device pairing contracts: one short code, then a revocable device credential."""

from typing import Annotated

from pydantic import Field

from packages.contracts.companion import CompanionWire, Timestamp

DeviceID = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{32}$")]
DeviceCredential = Annotated[str, Field(strict=True, pattern=r"^kny_refr_[A-Za-z0-9_-]{32,128}$")]


class OwnerPairingIssued(CompanionWire):
    pairing_code: str = Field(pattern=r"^[2-9A-HJKMNP-Z]{4}-[2-9A-HJKMNP-Z]{4}$")
    expires_at: Timestamp


class OwnerPairingRedeem(CompanionWire):
    # Typed by a person: case, spaces and dashes are normalized by the host.
    code: str = Field(min_length=8, max_length=32)
    # 50 devices with fully escaped names must still fit the 64 KiB host store.
    device_name: str = Field(min_length=1, max_length=60)


class OwnerDeviceRenew(CompanionWire):
    refresh_token: DeviceCredential


class OwnerDeviceSession(CompanionWire):
    device_id: DeviceID
    session_token: str = Field(pattern=r"^kny_sess_[A-Za-z0-9_-]{32,128}$")
    expires_at: Timestamp
    refresh_expires_at: Timestamp


class OwnerDeviceIssued(OwnerDeviceSession):
    refresh_token: DeviceCredential


class OwnerDevice(CompanionWire):
    device_id: DeviceID
    device_name: str = Field(max_length=120)
    created_at: Timestamp
    last_used_at: Timestamp | None = None
    expires_at: Timestamp


class OwnerDevicePage(CompanionWire):
    devices: list[OwnerDevice] = Field(max_length=50)
