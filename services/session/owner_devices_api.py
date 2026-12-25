"""Owner device pairing, renewal and revocation routes on the Session service."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path

from packages.contracts.companion import CompanionWire
from packages.contracts.owner_devices import (
    OwnerDeviceIssued,
    OwnerDevicePage,
    OwnerDeviceRenew,
    OwnerDeviceSession,
    OwnerPairingIssued,
    OwnerPairingRedeem,
)
from services.common.owner_devices import OwnerDevices
from services.session.companion_api import control_route


def install_owner_devices(app, auth):
    if auth.token_store_path is None:
        return  # Device credentials exist only beside a host credential store.
    devices = OwnerDevices(auth.token_store_path.parent, clock=auth._session_clock)
    router = APIRouter(prefix="/v1/owner", route_class=control_route(auth, "Owner device"))
    owner = Depends(auth.require("owner"))

    def no_bearer(authorization: str = Header(default="")):
        if authorization:
            raise HTTPException(401, "This request does not accept a bearer")

    @router.post("/pairings", response_model=OwnerPairingIssued, dependencies=[owner])
    def pair(request: CompanionWire):
        return devices.issue_code()

    @router.post(
        "/pairings/redeem", response_model=OwnerDeviceIssued, dependencies=[Depends(no_bearer)]
    )
    def redeem(request: OwnerPairingRedeem):
        return devices.redeem(request.code, request.device_name)

    @router.post(
        "/devices/renew", response_model=OwnerDeviceSession, dependencies=[Depends(no_bearer)]
    )
    def renew(request: OwnerDeviceRenew):
        return devices.renew(request.refresh_token)

    @router.get("/devices", response_model=OwnerDevicePage, dependencies=[owner])
    def list_devices():
        return {"devices": devices.list()}

    @router.post(
        "/devices/{device_id}/revoke", response_model=OwnerDevicePage, dependencies=[owner]
    )
    def revoke(device_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], request: CompanionWire):
        devices.revoke(device_id)
        return {"devices": devices.list()}

    app.include_router(router)
