"""Local, read-only Tapo contact-sensor reader. GPL-3.0-or-later.

Each stdin line is {username,password,hubs:[{id,name,host}]}.
Each stdout line is {hubs:[...],sensors:[...]}; no credentials or raw errors.
The protocol contains device data only, with no display/RTSPView commands.
"""
import asyncio
import base64
import json
import logging
import socket
import sys
import uuid

from kasa import Discover
from kasa.exceptions import AuthenticationError, UnsupportedDeviceError
from tapo import ApiClient

logging.disable(logging.CRITICAL)


def sensor_record(hub_id, model, device_id, alias, info, value):
    if not str(model).upper().startswith("T110") or not device_id:
        return None
    if info.get("status") == "offline" or info.get("online") in (False, 0):
        value = None
    state = 2 if value is True or value == 1 else 1 if value is False or value == 0 else 0
    return {"hubId": hub_id, "deviceId": str(device_id)[:256],
            "name": str(alias or "Door sensor")[:100], "model": str(model)[:40], "state": state}


def contact(child, hub_id):
    if not str(child.model).upper().startswith("T110"):
        return None
    feature = child.features.get("is_open")
    return sensor_record(hub_id, child.model, child.device_id, child.alias, child.sys_info,
                         feature.value if feature is not None else child.sys_info.get("open"))


def collect_native_hub(packet, found):
    info = packet["discovery_response"].get("result") or {}
    model = str(info.get("device_model", ""))
    scheme = info.get("mgt_encrypt_schm") or {}
    if model.upper().startswith(("H100", "H200")) and (
        scheme.get("encrypt_type") == "TPAP" or isinstance(info.get("tpap"), dict)
        or (model.upper().startswith("H200") and scheme.get("is_support_https") is True)
    ):
        found[packet["meta"]["ip"]] = model


class NativeHub:
    def __init__(self, result):
        self.handler = result.handler
        self.model = result.model

    async def read_sensors(self, hub_id):
        sensors = []
        # Both hub families return up to ten child records per page.
        for start in range(0, 64, 10):
            page = await self.handler.get_child_device_list_json(start)
            children = page.get("child_device_list", [])
            for child in children[:64 - start]:
                nickname = child.get("nickname") or ""
                try:
                    nickname = base64.b64decode(nickname, validate=True).decode("utf-8")
                except (ValueError, UnicodeError):
                    pass
                item = sensor_record(hub_id, child.get("model"), child.get("device_id"),
                                     nickname, child, child.get("open"))
                if item:
                    sensors.append(item)
            if len(children) < 10:
                break
        return sensors

    async def disconnect(self):
        # The native client releases its session when the handler is dropped.
        self.handler = None


async def connect_hub(host, username, password):
    announced = {}
    try:
        legacy = await Discover.discover_single(
            host, username=username, password=password, timeout=5,
            on_discovered_raw=lambda packet: collect_native_hub(packet, announced))
    except UnsupportedDeviceError:
        if not announced:
            raise
        legacy = None
    if not announced:
        return legacy
    if legacy is not None:
        await legacy.disconnect()
    # H200 needs authenticated discovery for TPAP. Unicast only to the resolved hub.
    addresses = await asyncio.get_running_loop().getaddrinfo(host, 0, family=socket.AF_INET,
                                                             type=socket.SOCK_DGRAM)
    address = next((entry[4][0] for entry in addresses if entry[4][0] in announced), None)
    if address is None:
        return None
    discovery = await ApiClient(username, password).discover_devices(address, timeout_s=5)
    async for candidate in discovery:
        result = candidate.get()
        if result.address[0] == address and result.model.upper().startswith(("H100", "H200")):
            return NativeHub(result)
    return None


class Reader:
    def __init__(self):
        self.devices = {}
        self.auth_failures = {}

    async def close(self):
        for device in self.devices.values():
            try:
                await device.disconnect()
            except Exception:
                pass
        self.devices.clear()
        self.auth_failures.clear()

    async def read(self, request):
        if request.get("discoverHubs"):
            announced = {}
            devices = await Discover.discover(discovery_timeout=5, timeout=5,
                on_discovered_raw=lambda packet: collect_native_hub(packet, announced))
            try:
                names = dict(announced)
                for host, device in devices.items():
                    model = str(device.model)
                    if model.upper().startswith(("H100", "H200")):
                        names[host] = str(device.alias or model)
                hubs = [{"id": str(uuid.uuid4()), "name": name[:100], "host": host} for host, name in names.items()]
                return {"hubs": [], "sensors": [], "discoveredHubs": hubs[:64]}
            finally:
                for device in devices.values():
                    try:
                        await device.disconnect()
                    except Exception:
                        pass
        username, password = request["username"], request["password"]
        hubs = request["hubs"]
        if len(hubs) > 8:
            raise ValueError("Too many hubs")
        desired = {(h["host"], username, password) for h in hubs}
        self.auth_failures = {k: v for k, v in self.auth_failures.items() if k in desired}
        for key in list(self.devices):
            if key not in desired:
                device = self.devices.pop(key)
                await device.disconnect()

        async def hub_read(hub):
            key = (hub["host"], username, password)
            status = {"id": hub["id"], "name": hub["name"][:100], "model": "", "connected": False, "message": "Hub unavailable"}
            now = asyncio.get_running_loop().time()
            if key in self.auth_failures and self.auth_failures[key][0] > now:
                status["message"] = self.auth_failures[key][1]
                return status, []
            try:
                async with asyncio.timeout(15):
                    device = self.devices.get(key)
                    if device is None:
                        device = await connect_hub(hub["host"], username, password)
                        if device is None:
                            return status, []
                        self.devices[key] = device
                    status["model"] = str(device.model)[:40]
                    if not status["model"].upper().startswith(("H100", "H200")):
                        status["message"] = "This address is not an H100 or H200 hub. Discover hubs to check its current address."
                        self.devices.pop(key, None)
                        await device.disconnect()
                        return status, []
                    if isinstance(device, NativeHub):
                        sensors = await device.read_sensors(hub["id"])
                    else:
                        await device.update(update_children=False)
                        sensors = [item for c in device.children[:64] if (item := contact(c, hub["id"]))]
                    status.update(connected=True, message=f"Connected · {len(sensors)} T110 sensor(s)")
                    return status, sensors
            except Exception as error:
                # Native exceptions carry protocol error codes in their text. Never return raw errors.
                auth_error = isinstance(error, AuthenticationError) or any(
                    code in str(error) for code in ("TPAP_CREDENTIALS", "HASH_MISMATCH"))
                locked = "TPAP_AUTH_ATTEMPTS_LIMIT" in str(error)
                if locked:
                    status["message"] = "Hub temporarily locked. Pausing login attempts for 15 minutes."
                elif auth_error:
                    status["message"] = "Authentication failed. Check the Tapo account. Retrying in 15 minutes."
                elif "EXPECTED_INVALID_NONCE" in str(error) or "UnsupportedProtocol" in str(error):
                    status["message"] = "This hub firmware declined the local login protocol."
                else:
                    status["message"] = "Hub unavailable. Check the hub address and network."
                if locked or auth_error:
                    self.auth_failures[key] = (now + 900, status["message"])
            device = self.devices.pop(key, None)
            if device is not None:
                try:
                    await device.disconnect()
                except Exception:
                    pass
            return status, []

        results = await asyncio.gather(*(hub_read(h) for h in hubs))
        return {"hubs": [r[0] for r in results], "sensors": [s for r in results for s in r[1]]}


async def main():
    reader = Reader()
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline, 65537)
            if not line:
                break
            try:
                if len(line) > 65536:
                    break
                result = await reader.read(json.loads(line))
            except Exception:
                result = {"hubs": [], "sensors": []}
            print(json.dumps(result, ensure_ascii=True), flush=True)
    finally:
        await reader.close()


if __name__ == "__main__":
    asyncio.run(main())
