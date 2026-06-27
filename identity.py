"""
Outbound identity layer.
"""
from __future__ import annotations

import abc
import logging
import random
import time
from dataclasses import dataclass
from typing import Optional

from curl_cffi import requests as cffi_requests
from curl_cffi.curl import CurlOpt

logger = logging.getLogger("worldcup_poller.identity")


@dataclass
class Identity:
    name: str
    session: cffi_requests.Session
    warmed_up: bool = False
    consecutive_failures: int = 0
    banned: bool = False


class IdentityProvider(abc.ABC):
    @abc.abstractmethod
    def get_identity(self) -> Identity: ...

    @abc.abstractmethod
    def report_success(self, identity: Identity) -> None: ...

    @abc.abstractmethod
    def report_failure(self, identity: Identity, status_code: Optional[int]) -> None: ...


class SingleIdentityProvider(IdentityProvider):
    def __init__(self, impersonate: str = "chrome120"):
        self._impersonate = impersonate
        self._identity = self._build_identity()

    def _build_identity(self) -> Identity:
        session = cffi_requests.Session(impersonate=self._impersonate)
        # Force IPv4: on Windows, pymongo's SRV DNS lookup leaves the resolver
        # in a state where curl hangs waiting for IPv6 before falling back.
        session.curl.setopt(CurlOpt.IPRESOLVE, 1)
        return Identity(name="primary", session=session)

    def get_identity(self) -> Identity:
        return self._identity

    def report_success(self, identity: Identity) -> None:
        identity.consecutive_failures = 0

    def report_failure(self, identity: Identity, status_code: Optional[int]) -> None:
        identity.consecutive_failures += 1
        if status_code == 403:
            logger.warning(
                "Identity %s got 403 (consecutive failures: %d)",
                identity.name, identity.consecutive_failures,
            )


class RotatingProxyIdentityProvider(IdentityProvider):
    def __init__(self, proxy_urls: list[str], impersonate: str = "chrome120"):
        if not proxy_urls:
            raise ValueError("RotatingProxyIdentityProvider requires at least one proxy URL")
        self._impersonate = impersonate
        self._identities = [
            self._build_identity(f"proxy-{i}", url)
            for i, url in enumerate(proxy_urls)
        ]

    def _build_identity(self, name: str, proxy_url: str) -> Identity:
        session = cffi_requests.Session(
            impersonate=self._impersonate,
            proxies={"http": proxy_url, "https": proxy_url},
        )
        session.curl.setopt(CurlOpt.IPRESOLVE, 1)
        return Identity(name=name, session=session)

    def get_identity(self) -> Identity:
        candidates = [i for i in self._identities if not i.banned]
        if not candidates:
            logger.error("All proxy identities are banned; falling back to least-recently-failed")
            return min(self._identities, key=lambda i: i.consecutive_failures)
        return random.choice(candidates)

    def report_success(self, identity: Identity) -> None:
        identity.consecutive_failures = 0

    def report_failure(self, identity: Identity, status_code: Optional[int]) -> None:
        identity.consecutive_failures += 1
        if status_code == 403 and identity.consecutive_failures >= 3:
            identity.banned = True
            logger.error("Identity %s marked banned after repeated 403s", identity.name)


def warm_up(identity: Identity, homepage_url: str = "https://www.sofascore.com/") -> bool:
    try:
        resp = identity.session.get(homepage_url, timeout=15)
        identity.warmed_up = resp.status_code == 200
        if identity.warmed_up:
            time.sleep(random.uniform(0.8, 2.2))
        return identity.warmed_up
    except Exception as exc:
        logger.warning("Warm-up failed for identity %s: %s", identity.name, exc)
        identity.warmed_up = False
        return False