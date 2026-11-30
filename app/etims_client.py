"""Thin HTTP client for the eTIMS OSCU API. Works against the mock or the real KRA sandbox."""
import json
import time
from datetime import datetime
from typing import Callable, Optional

import httpx


class KRAUnavailable(Exception):
    """Network failure, timeout or 5xx: the request may be retried later."""


class KRARejected(Exception):
    """KRA answered but refused the request (resultCd != "000")."""

    def __init__(self, code: str, msg: str):
        super().__init__(f"[{code}] {msg}")
        self.code, self.msg = code, msg


class EtimsClient:
    def __init__(
        self,
        base_url: str,
        tin: str,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = 15.0,
        logger: Optional[Callable[..., None]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.tin = tin
        self.transport = transport
        self.timeout = timeout
        self.logger = logger

    async def call(self, endpoint: str, body: dict, bhf_id: str, cmc_key: Optional[str] = None) -> dict:
        headers = {"tin": self.tin, "bhfId": bhf_id, "Content-Type": "application/json"}
        if cmc_key:
            headers["cmcKey"] = cmc_key
        started = time.monotonic()
        status, response_body, result_cd, result_msg = None, None, None, None
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout) as http:
                resp = await http.post(f"{self.base_url}/{endpoint}", json=body, headers=headers)
            status = resp.status_code
            try:
                response_body = resp.json()
            except json.JSONDecodeError:
                response_body = {"raw": resp.text[:2000]}
            if status >= 500:
                result_msg = f"HTTP {status}"
                raise KRAUnavailable(f"KRA returned HTTP {status}")
            result_cd = response_body.get("resultCd")
            result_msg = response_body.get("resultMsg")
            if result_cd != "000":
                raise KRARejected(result_cd or "???", result_msg or f"HTTP {status}")
            return response_body.get("data") or {}
        except httpx.HTTPError as e:
            result_msg = f"{type(e).__name__}: {e}"
            raise KRAUnavailable(f"Could not reach KRA: {result_msg}") from e
        finally:
            if self.logger:
                self.logger(
                    ts=datetime.now().isoformat(timespec="seconds"),
                    endpoint=endpoint,
                    bhf_id=bhf_id,
                    http_status=status,
                    result_cd=result_cd,
                    result_msg=result_msg,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    request_json=json.dumps({"headers": _mask(headers), "body": body}, indent=2),
                    response_json=json.dumps(response_body, indent=2) if response_body is not None else None,
                )


def _mask(headers: dict) -> dict:
    out = dict(headers)
    if "cmcKey" in out:
        out["cmcKey"] = out["cmcKey"][:6] + "…"
    return out
