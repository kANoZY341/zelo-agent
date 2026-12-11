"""Private bounded Twilio Call resource check before issuing phone media."""

import asyncio
import base64
import json

import httpx

from app.twilio_voice_shape import _E164, _SID_ACCOUNT, _SID_CALL

MAX_CALL_RESOURCE_BYTES = 8192


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("twilio_call_resource_invalid")
        value[key] = item
    return value


async def verify_live_twilio_call(
    *,
    account_sid: str,
    call_sid: str,
    caller: str,
    called: str,
    auth_token: bytes,
    _transport: httpx.MockTransport | None = None,
) -> None:
    """Require a matching active inbound Call resource from fixed Twilio API."""

    if (
        type(account_sid) is not str
        or _SID_ACCOUNT.fullmatch(account_sid) is None
        or type(call_sid) is not str
        or _SID_CALL.fullmatch(call_sid) is None
        or type(caller) is not str
        or _E164.fullmatch(caller) is None
        or type(called) is not str
        or _E164.fullmatch(called) is None
        or type(auth_token) is not bytes
        or not 1 <= len(auth_token) <= 256
        or b":" in auth_token
        or b"\x00" in auth_token
        or (_transport is not None and type(_transport) is not httpx.MockTransport)
    ):
        raise ValueError("twilio_call_resource_configuration_invalid")
    url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls/{call_sid}.json"
    credentials = base64.b64encode(account_sid.encode("ascii") + b":" + auth_token).decode("ascii")
    headers = {
        "Authorization": f"Basic {credentials}",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    try:
        async with asyncio.timeout(25):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
                follow_redirects=False,
                trust_env=False,
                transport=_transport,
            ) as client:
                async with client.stream("GET", url, headers=headers) as response:
                    if (
                        response.status_code != 200
                        or response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        != "application/json"
                        or response.headers.get("content-encoding", "identity").strip().lower()
                        != "identity"
                    ):
                        raise PermissionError("twilio_call_resource_unavailable")
                    declared = response.headers.get("content-length")
                    if declared is not None and (
                        not declared.isascii()
                        or not declared.isdecimal()
                        or len(declared) > 5
                        or int(declared) > MAX_CALL_RESOURCE_BYTES
                    ):
                        raise ValueError("twilio_call_resource_invalid")
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        if len(chunk) > MAX_CALL_RESOURCE_BYTES - len(body):
                            raise ValueError("twilio_call_resource_invalid")
                        body.extend(chunk)
    except (TimeoutError, httpx.RequestError):
        raise PermissionError("twilio_call_resource_unavailable") from None
    try:
        value = json.loads(body, object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("twilio_call_resource_invalid") from None
    status = value.get("status") if type(value) is dict else None
    if (
        type(value) is not dict
        or value.get("sid") != call_sid
        or value.get("account_sid") != account_sid
        or value.get("from") != caller
        or value.get("to") != called
        or value.get("direction") != "inbound"
        or type(status) is not str
        or status not in {"ringing", "in-progress"}
    ):
        raise PermissionError("twilio_call_resource_mismatch")
