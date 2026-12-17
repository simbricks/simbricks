# Copyright 2024 Max Planck Institute for Software Systems, and
# National University of Singapore
#
# Permission is hereby granted, free of charge, to any person obtaining
# a copy of this software and associated documentation files (the
# "Software"), to deal in the Software without restriction, including
# without limitation the rights to use, copy, modify, merge, publish,
# distribute, sublicense, and/or sell copies of the Software, and to
# permit persons to whom the Software is furnished to do so, subject to
# the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
# IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
# CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
# TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
# SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time

import aiohttp
import httpx
from requests.auth import AuthBase

from .settings import client_settings

LOGGER = logging.getLogger(__name__)


class Token:
    def __init__(
        self,
        access_token: str,
        refresh_token: str,
        session_state: str,
        access_valid_until: int,
        refresh_valid_until: int,
        is_offline_token: bool,
    ):
        self.access_token: str = access_token
        self.refresh_token: str = refresh_token
        self.session_state: str = session_state
        self.access_valid_until: int = access_valid_until
        self.refresh_valid_until: int = refresh_valid_until
        self.is_offline_token: bool = is_offline_token

    def toJSON(self) -> dict:
        return self.__dict__

    def is_access_valid(self) -> bool:
        return self.access_valid_until > int(time.time())

    def is_refresh_valid(self) -> bool:
        return self.is_offline_token or self.refresh_valid_until > int(time.time())

    def store_token(self, filename: str) -> None:
        with open(filename, "w") as fh:
            json.dump(self.toJSON(), fh)

    @staticmethod
    def load_token(filename: str) -> Token | None:
        if os.path.isfile(filename):
            with open(filename) as fh:
                json_token = json.load(fh)
                return Token(
                    access_token=json_token["access_token"],
                    refresh_token=json_token["refresh_token"],
                    session_state=json_token["session_state"],
                    access_valid_until=int(json_token["access_valid_until"]),
                    refresh_valid_until=int(json_token["refresh_valid_until"]),
                    is_offline_token=json_token["is_offline_token"],
                )
        return None

    @staticmethod
    def parse_from_resp(json_obj, is_offline_token: bool) -> Token:
        access_valid_until = int(time.time()) - 10 + int(json_obj["expires_in"])
        refresh_valid_until = int(time.time()) - 10 + int(json_obj["refresh_expires_in"])

        return Token(
            access_token=json_obj["access_token"],
            refresh_token=json_obj["refresh_token"],
            session_state="",
            access_valid_until=access_valid_until,
            refresh_valid_until=refresh_valid_until,
            is_offline_token=is_offline_token,
        )


class TokenClient:
    def __init__(
        self,
        device_auth_url: str = client_settings().auth_dev_url,
        token_url: str = client_settings().auth_token_url,
        client_id: str = client_settings().auth_client_id,
    ):
        self._device_auth_url: str = device_auth_url
        self._token_url: str = token_url
        self._client_id: str = client_id

    async def retrieve_token(self) -> Token:

        token = None

        timeout = aiohttp.ClientTimeout(total=client_settings().timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            # get device_code, interval, verification_uri, user_code
            device_code = None
            interval = None
            verification_uri = None
            user_code = None
            request_data = {"client_id": self._client_id}
            if client_settings().auth_offline_token:
                request_data["scope"] = "offline_access"
            async with session.post(url=self._device_auth_url, data=request_data) as resp:
                resp.raise_for_status()  # TODO: handel gracefully

                json_resp = await resp.json()
                device_code = json_resp["device_code"]
                interval = json_resp["interval"]
                verification_uri = json_resp["verification_uri"]
                user_code = json_resp["user_code"]

            assert device_code and interval and verification_uri and user_code

            # retrieve valid token upon successfull user authentication
            print(f"Please visit {verification_uri} in the browser")
            print(f"There, enter the code: {user_code}")
            print("Waiting...")
            sys.stdout.flush()
            while True:
                time.sleep(interval)  # TODO: check timeout...

                async with session.post(
                    url=self._token_url,
                    data={
                        "client_id": self._client_id,
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "device_code": device_code,
                    },
                ) as resp:
                    if resp.status >= 500:
                        raise Exception(
                            f"{resp.status} error while trying toi recieve token"
                        )  # TODO: handel gracefully

                    json_resp = await resp.json()
                    if "error" in json_resp and json_resp["error"] != "authorization_pending":
                        raise Exception(f"error retrievening retrieving token: {json_resp}")
                    elif "error" not in json_resp:
                        token = Token.parse_from_resp(
                            json_obj=json_resp,
                            is_offline_token=client_settings().auth_offline_token,
                        )
                        break

        assert token
        return token

    async def refresh_token(self, old_token: Token) -> Token:

        assert old_token.is_refresh_valid()

        token = None
        timeout = aiohttp.ClientTimeout(total=client_settings().timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            # get device_code, interval, verification_uri, user_code
            async with session.post(
                url=self._token_url,
                data={
                    "client_id": self._client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": old_token.refresh_token,
                },
            ) as resp:
                resp.raise_for_status()  # TODO: handel gracefully

                json_resp = await resp.json()

                if "error" in json_resp:
                    raise Exception(f"error refreshing token: {json_resp}")

                token = Token.parse_from_resp(
                    json_obj=json_resp, is_offline_token=old_token.is_offline_token
                )

        assert token
        return token


class TokenProvider:
    def __init__(self) -> None:
        self._toke_filepath: str = "auth.json"
        self._token: Token | None = None
        self._toke_client = TokenClient()
        # A threading lock, as tokens are also requested from the telemetry exporter's
        # background thread, which runs its own event loop (see SimBricksRequestsAuth).
        self._lock = threading.Lock()

    def _access_valid(self) -> bool:
        """Internal function that returns true iff the cached token is still valid.
        Must be called with the lock held.
        """
        return self._token is not None and self._token.is_access_valid()

    def _refresh_valid(self) -> bool:
        """Internal function that returns true iff the cached token can still be refreshed.
        Must be called with the lock held.
        """
        return self._token is not None and self._token.is_refresh_valid()

    async def _refresh_token(self) -> None:
        """Internal function that tries to retrieve or refresh a token.
        Must be called with the lock held.
        """
        if self._token is None:
            self._token = Token.load_token(self._toke_filepath)

        if self._access_valid():
            return

        if self._refresh_valid():
            assert self._token
            LOGGER.info(f"refreshing access token (thread: {threading.current_thread().name})")
            self._token = await self._toke_client.refresh_token(old_token=self._token)
        else:
            LOGGER.info(f"retrieving new token (thread: {threading.current_thread().name})")
            self._token = await self._toke_client.retrieve_token()

        assert self._token
        self._token.store_token(self._toke_filepath)
        LOGGER.info(
            f"stored new token, access token valid until {time.ctime(self._token.access_valid_until)}"
        )

    async def access_token(self) -> str:
        """Return a valid access token that can be used as Bearer token to make requests.

        Examples:
            access_token = await token_provider.access_token()
            request.headers[Authorization] = f"Bearer {access_token}"
        """
        # Poll instead of blocking: waiting on a threading primitive would block the whole
        # event loop, possibly while another task on this loop holds the lock.
        while not self._lock.acquire(blocking=False):
            await asyncio.sleep(0.01)
        try:
            await self._refresh_token()
            assert self._token
            return self._token.access_token
        finally:
            self._lock.release()


class SimBricksHttpxAuth(httpx.Auth):
    prefix: str = "Bearer"
    auth_header_name: str = "Authorization"
    retry: bool = True

    def __init__(
        self, token_provider: TokenProvider, disable_auth: bool = client_settings().disable_auth
    ):
        self._token_provider = token_provider
        self._disable_auth = disable_auth

    def sync_auth_flow(self, request: httpx.Request):
        raise RuntimeError(f"Cannot use sync authentication with {self.__class__.__qualname__}")

    async def _update_token_on_req(self, request: httpx.Request) -> None:
        # set access token in request header
        access_token = await self._token_provider.access_token()
        request.headers[self.auth_header_name] = f"{self.prefix} {access_token}"

    async def async_auth_flow(self, request: httpx.Request):
        if not self._disable_auth:
            # set access token
            await self._update_token_on_req(request)
        yield request


class SimBricksRequestsAuth(AuthBase):
    """
    Class to directly hook into the requests library to inject the freshest
    cached token right before a request is made.

    Example:
        the OTEL export batch is sent.
    """

    prefix: str = "Bearer"
    auth_header_name: str = "Authorization"

    def __init__(self, token_provider: TokenProvider):
        self._token_provider: TokenProvider = token_provider

    def __call__(self, r):
        fresh_token = asyncio.run(self._token_provider.access_token())
        r.headers[self.auth_header_name] = f"{self.prefix} {fresh_token}"
        return r


__token_provider = TokenProvider()


def token_provider() -> TokenProvider:
    return __token_provider


__simbricks_httpx_auth = SimBricksHttpxAuth(token_provider())


def simbricks_httpx_auth() -> SimBricksHttpxAuth:
    return __simbricks_httpx_auth


__simbricks_requests_auth = SimBricksRequestsAuth(token_provider())


def simbricks_requests_auth() -> SimBricksRequestsAuth:
    return __simbricks_requests_auth
