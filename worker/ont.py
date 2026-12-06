#!/usr/bin/env python3
"""
JSP Extender Control — Huawei ONT connected-device reader.

The bridge runs on the same LAN as the extenders, so it can log in to a unit's
web UI and read its DHCP/WLAN client table:

    GET  /asp/GetRandCount.asp                   -> one-time login token
    POST /login.cgi                              -> session cookie ("sid=...")
    GET  /html/bbsp/common/GetLanUserDevInfo.asp  -> USERDevice(...) rows

The client page is a JavaScript file that instantiates USERDevice objects, e.g.

    new USERDevice("...UserDev.4","192\\x2e168\\x2e100\\x2e141","ac\\x3a...",
                   "SSID1","DHCP","","Online","WIFI","91\\x3a30","P110",...)

Values are dot/colon escaped as \\xNN, so they are unescaped after parsing.

Verified against an EchoLife EG8245H5 (both the client login root/adminHW and
the technician login telecomadmin/admintelecom work).
"""

from __future__ import annotations

import base64
import logging
import re
import time
from typing import Any

import requests

log = logging.getLogger("bridge.ont")

RAND_PATH = "/asp/GetRandCount.asp"
LOGIN_PATH = "/login.cgi"
DEV_INFO_PATH = "/html/bbsp/common/GetLanUserDevInfo.asp"
# Wi-Fi stations associated with the unit's own radios. This is the only place
# that lists wireless clients when the unit runs in extender/bridge mode and the
# upstream modem hands out the DHCP leases.
ASSOC_PATH = "/html/amp/wlaninfo/getassociateddeviceinfo.asp"

# Re-login at most this often per unit: the ONT web UI allows one session, so
# hammering it would keep kicking the owner out of their own admin page.
SESSION_TTL_SECONDS = 10 * 60
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JSP-Extender-Bridge"

_DEVICE_CALL = re.compile(r"new\s+USERDevice\(([^()]*)\)")
_ASSOC_CALL = re.compile(r"new\s+stAssociatedDevice\(([^()]*)\)")
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
_HEX_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{2})")

# Argument order of the USERDevice constructor in GetLanUserDevInfo.asp.
_FIELDS = (
    "domain",
    "ip",
    "mac",
    "port",
    "ip_type",
    "dev_type",
    "status",
    "port_type",
    "time",
    "hostname",
    "ipv4",
    "ipv6",
)

# Argument positions inside stAssociatedDevice(...): MAC, RSSI, mode, IPv4.
_ASSOC_MAC = 1
_ASSOC_SIGNAL = 5
_ASSOC_MODE = 9
_ASSOC_IP = 17

MAX_CLIENTS = 50


class OntError(RuntimeError):
    """Raised when the extender's web UI cannot be read."""


def _decode(response: requests.Response) -> str:
    """Decode a body that may be UTF-8 with a BOM, or GBK on older firmware."""
    raw = response.content
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _unescape(value: str) -> str:
    return _HEX_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), value)


def _clean(value: str) -> str:
    text = value.strip()
    return "" if text in ("--", "") else text


def parse_clients(script: str) -> list[dict[str, str]]:
    """Extract the online clients from the GetLanUserDevInfo.asp body."""
    clients: list[dict[str, str]] = []
    seen: set[str] = set()

    for match in _DEVICE_CALL.finditer(script):
        values = [_unescape(value) for value in _STRING.findall(match.group(1))]
        if len(values) < len(_FIELDS):
            continue

        record = dict(zip(_FIELDS, values))
        if record["status"].strip().lower() != "online":
            continue
        if record["ipv4"].strip() != "1":
            continue

        ip = _clean(record["ip"])
        mac = _clean(record["mac"]).lower()
        if not ip or not mac or mac in seen:
            continue
        seen.add(mac)

        is_wifi = record["port_type"].strip().upper() == "WIFI"
        clients.append(
            {
                "ip": ip,
                "mac": mac,
                "hostname": _clean(record["hostname"]),
                "port": _clean(record["port"]),
                "connection": "Wi-Fi" if is_wifi else "Ethernet",
            }
        )

    clients.sort(key=lambda client: (client["hostname"].lower(), client["ip"]))
    return clients[:MAX_CLIENTS]


def parse_associated(script: str) -> list[dict[str, str]]:
    """Wi-Fi stations from getassociateddeviceinfo.asp."""
    stations: list[dict[str, str]] = []
    seen: set[str] = set()

    for match in _ASSOC_CALL.finditer(script):
        values = [_unescape(value) for value in _STRING.findall(match.group(1))]
        if len(values) <= _ASSOC_IP:
            continue

        mac = values[_ASSOC_MAC].strip().lower()
        if not mac or mac in seen:
            continue
        seen.add(mac)

        mode = values[_ASSOC_MODE].strip().lower()
        stations.append(
            {
                "mac": mac,
                "ip": "" if values[_ASSOC_IP].strip() in ("", "0.0.0.0") else values[_ASSOC_IP].strip(),
                "band": "5 GHz" if mode.startswith("11a") else "2.4 GHz",
                "mode": mode,
                "signal": _clean(values[_ASSOC_SIGNAL]),
            }
        )

    return stations


class OntPoller:
    """Logs in to Huawei ONT web UIs and returns their connected devices."""

    def __init__(self, username: str, password: str, timeout: float = 6.0) -> None:
        self._username = username
        self._password = password
        self._timeout = timeout
        self._sessions: dict[str, tuple[requests.Session, float]] = {}

    def _login(self, host: str) -> requests.Session:
        session = requests.Session()
        # Never send LAN traffic through a system proxy.
        session.trust_env = False
        session.headers.update({"User-Agent": USER_AGENT})
        session.cookies.set("Cookie", "body:Language:english:id=-1")

        token_response = session.get(f"http://{host}{RAND_PATH}", timeout=self._timeout)
        token_response.raise_for_status()
        token = _decode(token_response).strip()
        if not token:
            raise OntError("the extender did not return a login token")

        payload = {
            "UserName": self._username,
            "PassWord": base64.b64encode(self._password.encode("utf-8")).decode("ascii"),
            "Language": "english",
            "x.X_HW_Token": token,
        }
        login_response = session.post(f"http://{host}{LOGIN_PATH}", data=payload, timeout=self._timeout)
        login_response.raise_for_status()
        if "index.asp" not in _decode(login_response):
            raise OntError("the extender rejected the login credentials")

        return session

    def _session(self, host: str) -> requests.Session:
        cached = self._sessions.get(host)
        now = time.monotonic()
        if cached and now - cached[1] < SESSION_TTL_SECONDS:
            return cached[0]
        session = self._login(host)
        self._sessions[host] = (session, now)
        return session

    def forget(self, host: str) -> None:
        self._sessions.pop(host, None)

    def _fetch(self, host: str, path: str, marker: str) -> str:
        """GET a data page, logging in again once if the session went stale."""
        session = self._session(host)
        response = session.get(f"http://{host}{path}", timeout=self._timeout)
        response.raise_for_status()
        body = _decode(response)
        if marker in body:
            return body

        # An idle session redirects to the login page, so log in again once.
        self.forget(host)
        session = self._login(host)
        self._sessions[host] = (session, time.monotonic())
        response = session.get(f"http://{host}{path}", timeout=self._timeout)
        response.raise_for_status()
        body = _decode(response)
        if marker not in body:
            raise OntError(f"{path} did not return {marker}")
        return body

    def clients(self, host: str) -> list[dict[str, str]]:
        """Devices in the unit's own DHCP client table (wired, or a router)."""
        return parse_clients(self._fetch(host, DEV_INFO_PATH, "USERDevice"))

    def associated_clients(self, host: str) -> list[dict[str, str]]:
        """Wi-Fi stations currently associated with the unit's radios."""
        return parse_associated(self._fetch(host, ASSOC_PATH, "stAssociatedDevice"))
