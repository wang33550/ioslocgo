"""命令行接口测试。

只覆盖不依赖真实设备的路径：参数解析、坐标转换输出、错误提示与交互时序。
需要设备的命令由集成测试手动验证。
"""

from __future__ import annotations

import asyncio

import pytest

from ioslocgo import cli
from ioslocgo.cli import build_parser, main
from ioslocgo.preflight import CheckResult, DeviceInfo, Status
from ioslocgo.tunnel import TunnelError


class TestParser:
    def test_convert_defaults_to_gcj02(self) -> None:
        args = build_parser().parse_args(["convert", "30.0", "120.0"])
        assert args.source == "gcj02"

    def test_rejects_unknown_source(self) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["convert", "30.0", "120.0", "--source", "xyz"])

    def test_requires_subcommand(self) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args([])

    def test_set_parses_coordinates(self) -> None:
        args = build_parser().parse_args(
            ["set", "30.259150", "120.151450", "--rsd", "fd00::1 61051"]
        )
        assert args.latitude == pytest.approx(30.25915)
        assert args.longitude == pytest.approx(120.15145)

    def test_negative_longitude(self) -> None:
        """西半球坐标为负，不应被误判为选项。"""
        args = build_parser().parse_args(["convert", "40.69", "--", "-74.04"])
        assert args.longitude == pytest.approx(-74.04)

    @pytest.mark.parametrize(
        "tokens,exp_lat,exp_lng",
        [
            (["convert", "30.259150,120.151450"], 30.25915, 120.15145),
            (["set", "40.69,-74.04"], 40.69, -74.04),
            (["convert", "30.259150,", "120.151450"], 30.25915, 120.15145),
        ],
    )
    def test_comma_separated_coordinates(
        self, tokens: list[str], exp_lat: float, exp_lng: float
    ) -> None:
        args = build_parser().parse_args(tokens)
        assert args.latitude == pytest.approx(exp_lat)
        assert args.longitude == pytest.approx(exp_lng)

    def test_udid_and_play_options(self) -> None:
        args = build_parser().parse_args(
            [
                "play",
                "route.gpx",
                "--source",
                "gcj02",
                "--randomness",
                "1.5",
                "--disable-sleep",
                "--skip-check",
                "--udid",
                "00001111-000A1111A1A11A1E",
            ]
        )
        assert args.source == "gcj02"
        assert args.randomness == pytest.approx(1.5)
        assert args.disable_sleep is True
        assert args.skip_check is True
        assert args.udid == "00001111-000A1111A1A11A1E"

    def test_lnglat_flag_on_set_and_convert(self) -> None:
        args_c = build_parser().parse_args(
            ["convert", "--lnglat", "120.151450,30.259150"]
        )
        assert args_c.lnglat is True
        assert args_c.latitude == pytest.approx(120.15145)
        assert args_c.longitude == pytest.approx(30.25915)

        args_s = build_parser().parse_args(
            ["set", "120.151450,30.259150", "--lnglat"]
        )
        assert args_s.lnglat is True

    def test_doctor_redact_and_devices_mount_subcommands(self) -> None:
        args_doc = build_parser().parse_args(["doctor", "--redact"])
        assert args_doc.redact is True
        assert build_parser().parse_args(["devices"]).command == "devices"
        args_mount = build_parser().parse_args(["mount", "--udid", "UDID-1"])
        assert args_mount.udid == "UDID-1"


class TestConvertCommand:
    def test_prints_offset_for_gcj02(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["convert", "30.259150", "120.151450", "--source", "gcj02"]) == 0
        out = capsys.readouterr().out
        assert "WGS-84" in out
        assert "偏移" in out

    def test_lnglat_swaps_order_before_convert(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        assert main(["convert", "--lnglat", "120.151450,30.259150", "--source", "gcj02"]) == 0
        out = capsys.readouterr().out
        assert "30.259150, 120.151450" in out
        assert "WGS-84" in out

    def test_no_offset_line_for_wgs84(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["convert", "30.0", "120.0", "--source", "wgs84"]) == 0
        assert "偏移" not in capsys.readouterr().out

    def test_swapped_coords_return_error(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["convert", "120.151450", "30.259150"]) == 1
        err = capsys.readouterr().err
        assert "写反" in err
        assert "--lnglat" in err


class TestRsdParsing:
    """--rsd 接受多种粘贴格式，非法端口应报友好错误。"""

    @pytest.mark.parametrize(
        "value",
        [
            "fd13:d8fb:3cd1::1 61051",
            "fd13:d8fb:3cd1::1,61051",
            "RSD Address: fd13:d8fb:3cd1::1\nRSD Port: 61051",
        ],
    )
    def test_accepted_formats(self, value: str, capsys: pytest.CaptureFixture) -> None:
        """格式可解析时不应报参数错误。

        clear 会因无真实隧道而失败，但错误信息应指向连接而非解析。
        """
        code = main(["clear", "--rsd", value])
        assert code == 1
        assert "无法解析" not in capsys.readouterr().err

    @pytest.mark.parametrize(
        "value",
        [
            "garbage",
            "fd00::1 abc",
            "fd00::1 0",
            "fd00::1 70000",
        ],
    )
    def test_invalid_rsd_rejected(self, value: str) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["clear", "--rsd", value])
        assert "无法解析" in str(exc.value)
        assert "省略" in str(exc.value)

    def test_missing_rsd_is_allowed(self) -> None:
        """省略 --rsd 表示走进程内的免提权隧道，不应报参数错误。"""
        args = build_parser().parse_args(["clear"])
        assert args.rsd is None


class TestRunUntilInterrupt:
    def test_tunnel_failure_does_not_claim_success(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        async def failing(stop, on_ready):
            raise TunnelError("连接失败")

        code = asyncio.run(cli._run_until_interrupt(failing, "已下发模拟定位"))
        captured = capsys.readouterr()
        assert code == 1
        assert "已下发模拟定位" not in captured.out
        assert "已停止，设备恢复真实定位" not in captured.out
        assert "连接失败" in captured.err

    def test_ready_then_stop_prints_lifecycle(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        async def succeed(stop, on_ready):
            on_ready()
            stop.set()
            await stop.wait()

        code = asyncio.run(cli._run_until_interrupt(succeed, "已下发模拟定位：30.0, 120.0"))
        out = capsys.readouterr().out
        assert code == 0
        assert "正在连接设备并建立隧道" in out
        assert "已下发模拟定位：30.0, 120.0" in out
        assert "已停止，设备恢复真实定位" in out


class TestDoctorDevicesMountCommands:
    def test_doctor_redact_hides_udid_and_prints_summary(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        monkeypatch.setattr(
            cli,
            "run_all_checks",
            lambda serial=None: [
                CheckResult("Apple 驱动服务", Status.OK, "运行中"),
                CheckResult(
                    "设备连接",
                    Status.OK,
                    "张三的iPhone / iPhone15,4 / iOS 27.0",
                    "  - 00001111-000A1111A1A11A1E",
                ),
            ],
        )
        code = main(["doctor", "--redact"])
        out = capsys.readouterr().out
        assert code == 0
        assert "环境摘要" in out
        assert "张三" not in out
        assert "<已隐藏>" in out
        assert "00001111" not in out
        assert "<UDID>" in out

    def test_devices_prints_list(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        async def fake_list():
            return [
                DeviceInfo(
                    udid="00001111-000A1111A1A11A1E",
                    name="TestPhone",
                    product="iPhone15,4",
                    version="27.0",
                )
            ]

        monkeypatch.setattr(cli, "list_connected_devices", fake_list)
        code = main(["devices"])
        out = capsys.readouterr().out
        assert code == 0
        assert "TestPhone" in out
        assert "00001111-000A1111A1A11A1E" in out

    def test_mount_command_outputs(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        async def fake_mount_new(_rsd, serial=None):
            assert serial == "UDID-1"
            return True

        monkeypatch.setattr(cli, "mount_ddi", fake_mount_new)
        assert main(["mount", "--udid", "UDID-1"]) == 0
        assert "挂载成功" in capsys.readouterr().out

        async def fake_mount_already(_rsd, serial=None):
            return False

        monkeypatch.setattr(cli, "mount_ddi", fake_mount_already)
        assert main(["mount"]) == 0
        assert "已挂载" in capsys.readouterr().out
