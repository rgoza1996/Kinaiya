"""Owner-only switch for experimental Converse tools; saving starts nothing."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from packages.providers.chat_tools import supports_chat_tools
from services.converse.embedding import host_model_selected
from services.converse.intent import OwnerIntentConflict
from services.converse.tools import TOOLS

# Saved profiles whose adapter offers tools; checked without opening a connection.
CATALOG_PROVIDERS = {"openai-compatible", "meta"}
NO_STORE = {"Cache-Control": "no-store"}


class ConverseToolsChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    expected_revision: StrictInt = Field(ge=0, le=9_007_199_254_740_991)


def install_tool_controls(app, runtime, auth):
    routes = APIRouter(prefix="/v1/converse/options", dependencies=[Depends(auth.require("owner"))])

    def error(status, detail):
        return HTTPException(status, detail, headers=NO_STORE)

    def available():
        settings = getattr(runtime, "tools", None)
        if settings is None:
            raise error(503, "Converse tool settings are unavailable")
        return settings

    def response(record):
        try:
            supported = (
                supports_chat_tools(runtime.provider)
                if host_model_selected(runtime)
                else runtime.selected_provider_info().provider in CATALOG_PROVIDERS
            )
        except Exception:
            supported = False
        if getattr(runtime, "native_audio", None) is not None:
            supported = False
        return JSONResponse(
            {
                "contract_version": 1,
                "enabled": record.enabled,
                "revision": record.revision,
                "model_supported": supported,
                "tools": [tool.name for tool in TOOLS],
            },
            headers=NO_STORE,
        )

    @routes.get("/tools")
    async def inspect():
        try:
            return response(available().setting.read())
        except (OSError, ValueError):
            raise error(503, "Converse tool settings are unavailable") from None

    @routes.post("/tools")
    async def change(request: ConverseToolsChange):
        owner = available()
        try:
            return response(
                owner.setting.set(request.enabled, expected_revision=request.expected_revision)
            )
        except OwnerIntentConflict:
            raise error(409, "Converse tool settings changed; reload them first") from None
        except (OSError, ValueError, OverflowError):
            raise error(503, "Converse tool settings could not be saved") from None

    app.include_router(routes)
