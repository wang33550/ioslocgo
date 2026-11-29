"""环境自检模块单元测试（不依赖真实 USB 设备）。"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from ioslocgo import preflight
from ioslocgo.preflight import Status


class _FakeLockdown:
    def __init__(
        self,
        *,
        short_info: dict | None = None,
        version: str = "27.0",
        devmode: bool = True,
        devmode_exc: Exception | None = None,
    ) -> None:
        self.short_info = short_info or {}
        self.product_version = version
        self._devmode = devmode
        self._devmode_exc = devmode_exc
        self.closed = False

    async def __aenter__(self) -> _FakeLockdown:
        return self

    async def __aexit__(self, *args) -> None:
        self.closed = True

    async def get_developer_mode_status(self) -> bool:
        if self._devmode_exc is not None:
            raise self._devmode_exc
        return self._devmode


class TestCheckAppleService:
    def test_skips_on_non_windows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight.sys, "platform", "linux")
        res = preflight.check_apple_service()
        assert res.status is Status.SKIP
        assert res.ok

    def test_skips_when_sc_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight.sys, "platform", "win32")
        monkeypatch.setattr(preflight.shutil, "which", lambda _cmd: None)
        res = preflight.check_apple_service()
        assert res.status is Status.SKIP

    def test_fails_when_service_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight.sys, "platform", "win32")
        monkeypatch.setattr(preflight.shutil, "which", lambda _cmd: "sc.exe")
        monkeypatch.setattr(preflight, "_run", lambda _cmd: (1060, "[SC] OpenService FAILED 1060"))
        res = preflight.check_apple_service()
        assert res.status is Status.FAIL
        assert "未安装" in res.detail

    def test_fails_when_service_stopped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight.sys, "platform", "win32")
        monkeypatch.setattr(preflight.shutil, "which", lambda _cmd: "sc.exe")
        monkeypatch.setattr(preflight, "_run", lambda _cmd: (0, "STATE : 1  STOPPED"))
        res = preflight.check_apple_service()
        assert res.status is Status.FAIL
        assert "未运行" in res.detail

    def test_passes_when_running(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preflight.sys, "platform", "win32")
        monkeypatch.setattr(preflight.shutil, "which", lambda _cmd: "sc.exe")
        monkeypatch.setattr(preflight, "_run", lambda _cmd: (0, "STATE : 4  RUNNING"))
        res = preflight.check_apple_service()
        assert res.status is Status.OK


class TestCheckDevice:
    def _install_fake_pmd3(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        devices: list | None = None,
        list_exc: Exception | None = None,
        lockdown_factory=None,
    ) -> None:
        async def fake_list_devices():
            if list_exc is not None:
                raise list_exc
            return devices or []

        async def fake_create(serial: str | None = None):
            return lockdown_factory(serial)

        monkeypatch.setitem(
            sys.modules,
            "pymobiledevice3.usbmux",
            SimpleNamespace(list_devices=fake_list_devices),
        )
        monkeypatch.setitem(
            sys.modules,
            "pymobiledevice3.lockdown",
            SimpleNamespace(create_using_usbmux=fake_create),
        )

    def test_usbmux_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._install_fake_pmd3(monkeypatch, list_exc=OSError("socket closed"))
        res, info = asyncio.run(preflight.check_device())
        assert res.status is Status.FAIL
        assert "usbmuxd" in res.detail
        assert info is None

    def test_no_device(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._install_fake_pmd3(monkeypatch, devices=[])
        res, info = asyncio.run(preflight.check_device())
        assert res.status is Status.FAIL
        assert "未检测到设备" in res.detail
        assert info is None

    def test_single_device_closes_lockdown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        created: list[_FakeLockdown] = []

        def factory(_serial: str | None) -> _FakeLockdown:
            client = _FakeLockdown(
                short_info={
                    "DeviceName": "Test iPhone",
                    "ProductType": "iPhone15,4",
                    "ProductVersion": "27.0",
                }
            )
            created.append(client)
            return client

        self._install_fake_pmd3(
            monkeypatch,
            devices=[SimpleNamespace(serial="FAKE-UDID-1")],
            lockdown_factory=factory,
        )
        res, info = asyncio.run(preflight.check_device())
        assert res.status is Status.OK
        assert info == {
            "udid": "FAKE-UDID-1",
            "name": "Test iPhone",
            "product": "iPhone15,4",
            "version": "27.0",
        }
        assert created[0].closed is True

    def test_multiple_devices_hint_and_serial_selection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen_serials: list[str | None] = []

        def factory(serial: str | None) -> _FakeLockdown:
            seen_serials.append(serial)
            return _FakeLockdown(
                short_info={
                    "DeviceName": f"Dev-{serial}",
                    "ProductType": "iPhone15,4",
                    "ProductVersion": "27.0",
                }
            )

        devices = [SimpleNamespace(serial="UDID-A"), SimpleNamespace(serial="UDID-B")]
        self._install_fake_pmd3(monkeypatch, devices=devices, lockdown_factory=factory)

        res_default, _ = asyncio.run(preflight.check_device())
        assert "--udid" in res_default.detail
        assert seen_serials[-1] == "UDID-A"

        res_picked, info_picked = asyncio.run(preflight.check_device(serial="UDID-B"))
        assert res_picked.status is Status.OK
        assert info_picked is not None and info_picked["udid"] == "UDID-B"
        assert seen_serials[-1] == "UDID-B"

        res_missing, info_missing = asyncio.run(preflight.check_device(serial="NO-SUCH"))
        assert res_missing.status is Status.FAIL
        assert "UDID-A" in res_missing.hint and "UDID-B" in res_missing.hint
        assert info_missing is None

    def test_handshake_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def factory(_serial: str | None) -> _FakeLockdown:
            raise RuntimeError("pairing denied")

        self._install_fake_pmd3(
            monkeypatch,
            devices=[SimpleNamespace(serial="UDID-A")],
            lockdown_factory=factory,
        )
        res, info = asyncio.run(preflight.check_device())
        assert res.status is Status.FAIL
        assert "握手失败" in res.detail
        assert info is None


class TestCheckDeveloperModeAndFlow:
    def _set_lockdown(self, monkeypatch: pytest.MonkeyPatch, client: _FakeLockdown) -> list:
        calls: list[str | None] = []

        async def fake_create(serial: str | None = None):
            calls.append(serial)
            return client

        monkeypatch.setitem(
            sys.modules,
            "pymobiledevice3.lockdown",
            SimpleNamespace(create_using_usbmux=fake_create),
        )
        return calls

    def test_ios15_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeLockdown(version="15.8")
        self._set_lockdown(monkeypatch, client)
        res = asyncio.run(preflight.check_developer_mode(version="15.8"))
        assert res.status is Status.SKIP
        assert client.closed is True

    def test_enabled_passes_serial(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeLockdown(devmode=True)
        calls = self._set_lockdown(monkeypatch, client)
        res = asyncio.run(preflight.check_developer_mode(version="27.0", serial="UDID-B"))
        assert res.status is Status.OK
        assert calls == ["UDID-B"]
        assert client.closed is True

    def test_disabled_gives_hint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeLockdown(devmode=False)
        self._set_lockdown(monkeypatch, client)
        res = asyncio.run(preflight.check_developer_mode(version="27.0"))
        assert res.status is Status.FAIL
        assert "enable-devmode" in res.hint

    def test_query_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeLockdown(devmode_exc=RuntimeError("locked"))
        self._set_lockdown(monkeypatch, client)
        res = asyncio.run(preflight.check_developer_mode(version="27.0"))
        assert res.status is Status.FAIL
        assert "查询失败" in res.detail

    def test_run_all_short_circuits_on_service_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            preflight,
            "check_apple_service",
            lambda: preflight.CheckResult("Apple 驱动服务", Status.FAIL, "未运行"),
        )
        results = asyncio.run(preflight.run_all_checks_async())
        assert [r.status for r in results] == [Status.FAIL, Status.SKIP, Status.SKIP]

    def test_run_all_passes_selected_udid_to_devmode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            preflight,
            "check_apple_service",
            lambda: preflight.CheckResult("Apple 驱动服务", Status.OK, "运行中"),
        )

        async def fake_check_device(serial: str | None = None):
            return (
                preflight.CheckResult("设备连接", Status.OK, "ok"),
                {
                    "udid": "UDID-PICKED",
                    "name": "iPhone",
                    "product": "iPhone15,4",
                    "version": "27.0",
                },
            )

        seen: list[tuple[str | None, str | None]] = []

        async def fake_check_devmode(version: str | None = None, serial: str | None = None):
            seen.append((version, serial))
            return preflight.CheckResult("开发者模式", Status.OK, "已开启")

        monkeypatch.setattr(preflight, "check_device", fake_check_device)
        monkeypatch.setattr(preflight, "check_developer_mode", fake_check_devmode)

        results = asyncio.run(preflight.run_all_checks_async(serial="UDID-PICKED"))
        assert all(r.status is Status.OK for r in results)
        assert seen == [("27.0", "UDID-PICKED")]
