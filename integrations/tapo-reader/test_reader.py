import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch
from kasa.exceptions import UnsupportedDeviceError
from reader import Reader, contact


def child(value=None, **info):
    return SimpleNamespace(model="T110", alias="Door", device_id="sensor", sys_info=info,
                           features={} if value is None else {"is_open": SimpleNamespace(value=value)})


class ContactChecks(unittest.TestCase):
    def test_states(self):
        self.assertEqual(contact(child(True), "h")["state"], 2)
        self.assertEqual(contact(child(False), "h")["state"], 1)
        self.assertEqual(contact(child(), "h")["state"], 0)
        self.assertEqual(contact(child(open=True), "h")["state"], 2)
        self.assertEqual(contact(child(True, status="offline"), "h")["state"], 0)
        self.assertEqual(contact(child(False, online=False), "h")["state"], 0)

    def test_other_sensors_ignored(self):
        other = child(True)
        other.model = "T100"
        self.assertIsNone(contact(other, "h"))


class HubChecks(unittest.IsolatedAsyncioTestCase):
    async def test_network_discovery_without_credentials(self):
        devices = {"192.0.2.10": SimpleNamespace(model="H100", alias="Hall", disconnect=AsyncMock()),
                   "192.0.2.11": SimpleNamespace(model="H200", alias=None, disconnect=AsyncMock()),
                   "192.0.2.12": SimpleNamespace(model="P100", alias="Plug", disconnect=AsyncMock())}
        with patch("reader.Discover.discover", new=AsyncMock(return_value=devices)) as discover:
            result = await Reader().read({"discoverHubs": True})
            self.assertEqual([h["name"] for h in result["discoveredHubs"]], ["Hall", "H200"])
            self.assertEqual(len({h["id"] for h in result["discoveredHubs"]}), 2)
            self.assertEqual(result["sensors"], [])
            discover.assert_awaited_once_with(discovery_timeout=5, timeout=5, on_discovered_raw=ANY)
            for device in devices.values():
                device.disconnect.assert_awaited_once()

    async def test_tpap_scan_and_poll_both_hub_families(self):
        ip = "192.0.2.10"
        for model, scheme, tpap in (("H100", "TPAP", True), ("H200", "AES", True), ("H200", None, False)):
            with self.subTest(model=model, tpap=tpap):
                packet = {"meta": {"ip": ip}, "discovery_response": {"result": {
                    "device_model": model, "mgt_encrypt_schm": {"is_support_https": model == "H200"}}}}
                announcement = packet["discovery_response"]["result"]
                if scheme:
                    announcement["mgt_encrypt_schm"]["encrypt_type"] = scheme
                if tpap:
                    announcement["tpap"] = {"pake": ["2"]}

                async def scan(**kwargs):
                    kwargs["on_discovered_raw"](packet)
                    return {}

                legacy = SimpleNamespace(disconnect=AsyncMock())

                async def lookup(host, **kwargs):
                    kwargs["on_discovered_raw"](packet)
                    if model == "H100":
                        raise UnsupportedDeviceError("unknown protocol")
                    return legacy

                info = {"device_id": "sensor", "model": "T110", "nickname": "RG9vcg==", "open": True}
                handler = SimpleNamespace(get_child_device_list_json=AsyncMock(side_effect=[
                    {"child_device_list": [{"model": "T100"}] * 10}, {"child_device_list": [info]},
                    {"child_device_list": [dict(info, open=False)]},
                    {"child_device_list": [dict(info, status="offline")]},
                    {"child_device_list": [dict(info, open=None)]}]))
                result = SimpleNamespace(handler=handler, model=model, address=(ip, 80))

                async def candidates():
                    yield SimpleNamespace(get=lambda: result)

                request = {"username": "test", "password": "test-only",
                           "hubs": [{"id": "h", "name": "Hub", "host": ip}]}
                with (patch("reader.Discover.discover", side_effect=scan),
                      patch("reader.Discover.discover_single", side_effect=lookup),
                      patch("reader.ApiClient") as api):
                    reader = Reader()
                    found = await reader.read({"discoverHubs": True})
                    self.assertEqual([h["host"] for h in found["discoveredHubs"]], [ip])
                    api.assert_not_called()
                    discover = AsyncMock(return_value=candidates())
                    api.return_value.discover_devices = discover
                    for state in (2, 1, 0, 0):
                        data = await reader.read(request)
                        self.assertTrue(data["hubs"][0]["connected"], data)
                        self.assertEqual(data["sensors"], [dict(contact(child(), "h"), state=state)])
                    discover.assert_awaited_once_with(ip, timeout_s=5)
                    if model == "H200":
                        legacy.disconnect.assert_awaited_once()
                    await reader.close()

    async def test_wrong_address_does_not_try_switch_login(self):
        switch = SimpleNamespace(model="HS210", update=AsyncMock(), disconnect=AsyncMock())
        request = {"username": "test", "password": "test-only",
                   "hubs": [{"id": "h", "name": "Hub", "host": "192.0.2.10"}]}
        with patch("reader.Discover.discover_single", return_value=switch):
            data = await Reader().read(request)
        self.assertEqual(data["hubs"][0]["model"], "HS210")
        self.assertFalse(data["hubs"][0]["connected"])
        switch.update.assert_not_awaited()
        switch.disconnect.assert_awaited_once()

    async def test_tpap_authentication_pause_and_changed_account(self):
        for code in ("TPAP_CREDENTIALS", "TPAP_AUTH_ATTEMPTS_LIMIT"):
            request = {"username": "test", "password": "test-only",
                       "hubs": [{"id": "h", "name": "Hub", "host": "192.0.2.10"}]}
            with patch("reader.connect_hub", side_effect=RuntimeError(code + " secret")) as connect:
                reader = Reader()
                for _ in range(2):
                    data = await reader.read(request)
                    self.assertEqual(data["sensors"], [])
                    self.assertIn("15 minutes", data["hubs"][0]["message"])
                    self.assertNotIn("secret", str(data))
                self.assertEqual(connect.await_count, 1)
                await reader.read(dict(request, password="corrected"))
                self.assertEqual(connect.await_count, 2)

    async def test_both_hubs_reuse_and_failure(self):
        first = SimpleNamespace(model="H100", children=[child(True)], update=AsyncMock(), disconnect=AsyncMock())
        second = SimpleNamespace(model="H200", children=[child(False)], update=AsyncMock(), disconnect=AsyncMock())
        request = {"username": "test@example.invalid", "password": "test-only",
                   "hubs": [{"id": "one", "name": "One", "host": "one.example"}, {"id": "two", "name": "Two", "host": "two.example"}]}
        with patch("reader.Discover.discover_single", new=AsyncMock(side_effect=[first, second])) as discover:
            reader = Reader()
            data = await reader.read(request)
            self.assertEqual([s["state"] for s in data["sensors"]], [2, 1])
            self.assertEqual([s["hubId"] for s in data["sensors"]], ["one", "two"])
            await reader.read(request)
            self.assertEqual(discover.await_count, 2)
            first.update.side_effect = TimeoutError("never-expose-account-or-password")
            data = await reader.read(request)
            self.assertFalse(data["hubs"][0]["connected"])
            self.assertEqual(len(data["sensors"]), 1)
            self.assertNotIn("never-expose", str(data))
            await reader.close()
            second.disconnect.assert_awaited()


if __name__ == "__main__":
    unittest.main()
