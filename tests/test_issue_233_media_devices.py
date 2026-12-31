"""Regression tests for Issue #233 (mediaDevices authenticity & chassis/native gating)
and Issue #178 follow-ups (strict kind-scoped constraint matching & track settings alignment)."""

from __future__ import annotations

import http.server
import os
from pathlib import Path
import socketserver
import threading

import pytest

from moltskin._chromium import native as chromium_native
from moltskin.services.core import chromium
from moltskin import standalone


def _mock_prepare_launch(tmp_path: Path, monkeypatch, *, caps: frozenset[str], host_os: str, mac_desktop: bool = False):
    monkeypatch.setattr(
        chromium,
        "resolve_build",
        lambda _ver: chromium_native.InstalledBuild(tmp_path / "Chromium", "159.0.8154.113", caps),
    )
    monkeypatch.setattr(chromium, "check_access_policies", lambda *args: None)
    monkeypatch.setattr(chromium, "chromium_owns_directory", lambda _p: False)
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: host_os)
    monkeypatch.setattr(chromium, "_host_macos_is_desktop", lambda: mac_desktop)
    monkeypatch.setattr(chromium.macos_bundle, "ensure_browser_app_branded", lambda _b: None)


def test_prepare_launch_emits_native_media_devices_for_same_os_stealth(tmp_path: Path, monkeypatch):
    caps = frozenset({
        chromium_native.HARDWARE_PROFILE_CAPABILITY,
        chromium_native.MEDIA_DEVICES_CAPABILITY,
        chromium_native.PLATFORM_CAPABILITY,
    })
    _mock_prepare_launch(tmp_path, monkeypatch, caps=caps, host_os="macos", mac_desktop=True)
    args, _ = chromium.prepare_launch(
        tmp_path / "pf_stealth",
        "standard",
        True,
        chromium_platform="macos:15.5.0:arm64",
        hardware_seed=12345,
    )
    assert "--moltskin-hardware-seed=12345" in args
    assert "--moltskin-media-devices=native" in args


def test_prepare_launch_emits_virtual_chassis_for_noise_and_cross_os(tmp_path: Path, monkeypatch):
    caps = frozenset({
        chromium_native.HARDWARE_PROFILE_CAPABILITY,
        chromium_native.MEDIA_DEVICES_CAPABILITY,
        chromium_native.PLATFORM_CAPABILITY,
        chromium_native.SCREEN_METRICS_CAPABILITY,
        chromium_native.CANVAS_NOISE_CAPABILITY,
    })
    _mock_prepare_launch(tmp_path, monkeypatch, caps=caps, host_os="macos", mac_desktop=True)

    # Same-OS Mac mini / Studio with noise enabled -> virtual:desktop (no fake FaceTime camera)
    args_iso_desktop, _ = chromium.prepare_launch(
        tmp_path / "pf_iso_desk",
        "standard",
        True,
        chromium_platform="macos:15.5.0:arm64",
        hardware_seed=12345,
        canvas_noise_seed=999,
    )
    assert "--moltskin-media-devices=virtual:desktop" in args_iso_desktop

    # Same-OS macOS with MacBook Retina screen + noise -> virtual:laptop
    args_iso_laptop, _ = chromium.prepare_launch(
        tmp_path / "pf_iso_lap",
        "standard",
        True,
        chromium_platform="macos:15.5.0:arm64",
        chromium_screen="1512x982x24@2",
        hardware_seed=12345,
        canvas_noise_seed=999,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_iso_laptop

    # Cross-OS Windows on macOS host (even zero-noise!) -> virtual:laptop / virtual:desktop
    args_cross_win, _ = chromium.prepare_launch(
        tmp_path / "pf_win",
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="1920x1080x24@1",
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:laptop" in args_cross_win

    args_cross_win_4k, _ = chromium.prepare_launch(
        tmp_path / "pf_win_4k",
        "standard",
        True,
        chromium_platform="windows:15.0.0:x86_64",
        chromium_screen="2560x1440x24@1",
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:desktop" in args_cross_win_4k

    # Mobile preset -> virtual:mobile
    args_mobile, _ = chromium.prepare_launch(
        tmp_path / "pf_android",
        "standard",
        True,
        chromium_platform="android:15.0.0:arm64:Pixel 9",
        hardware_seed=12345,
    )
    assert "--moltskin-media-devices=virtual:mobile" in args_mobile


def test_prepare_launch_omits_media_devices_switch_on_legacy_kernels(tmp_path: Path, monkeypatch):
    caps = frozenset({chromium_native.HARDWARE_PROFILE_CAPABILITY})
    _mock_prepare_launch(tmp_path, monkeypatch, caps=caps, host_os="macos")
    args, _ = chromium.prepare_launch(
        tmp_path / "pf_legacy",
        "standard",
        True,
        hardware_seed=12345,
    )
    assert "--moltskin-hardware-seed=12345" in args
    assert not any(a.startswith("--moltskin-media-devices") for a in args)


def test_standalone_kernel_args_emits_media_devices_mode(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(standalone.host_platform, "family", "macos")
    monkeypatch.setattr(chromium, "_host_platform_family", lambda: "macos")
    monkeypatch.setattr(chromium, "_host_macos_is_desktop", lambda: True)
    monkeypatch.setattr(
        chromium_native,
        "resolve_build",
        lambda _ver=None: chromium_native.InstalledBuild(
            tmp_path / "Chromium",
            "159.0.8154.113",
            frozenset({
                chromium_native.HARDWARE_PROFILE_CAPABILITY,
                chromium_native.MEDIA_DEVICES_CAPABILITY,
                chromium_native.PLATFORM_CAPABILITY,
            }),
        ),
    )
    res_stealth = standalone.build_kernel_args(
        os_family="macos",
        seed=42,
        canvas_noise=False,
        client_rects_noise=False,
        audio_noise=False,
    )
    assert "--moltskin-media-devices=native" in res_stealth["args"]

    res_cross = standalone.build_kernel_args(
        os_family="windows",
        seed=42,
        canvas_noise=False,
        client_rects_noise=False,
        audio_noise=False,
    )
    assert any(a.startswith("--moltskin-media-devices=virtual:") for a in res_cross["args"])

    # Older prebuilt kernels without moltskin-media-devices capability must omit the switch cleanly.
    monkeypatch.setattr(
        chromium_native,
        "resolve_build",
        lambda _ver=None: chromium_native.InstalledBuild(
            tmp_path / "Chromium",
            "159.0.8154.113",
            frozenset({chromium_native.HARDWARE_PROFILE_CAPABILITY}),
        ),
    )
    res_legacy = standalone.build_kernel_args(os_family="macos", seed=42)
    assert "--moltskin-hardware-seed=" in " ".join(res_legacy["args"])
    assert not any(a.startswith("--moltskin-media-devices") for a in res_legacy["args"])


class _MediaProbeHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<!doctype html><title>media-233</title><canvas id='c' width='64' height='64'></canvas>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.mark.skipif(
    os.getenv("MOLTSKIN_TEST_NATIVE_BROWSERS") != "1",
    reason="needs installed Moltskin Chromium build",
)
def test_native_issue_233_and_178_media_devices_contract():
    from playwright.sync_api import sync_playwright

    binary, _, capabilities = chromium_native.probe_capabilities(chromium_native.default_binary())
    if chromium_native.MEDIA_DEVICES_CAPABILITY not in capabilities:
        pytest.skip("Installed Chromium kernel predates moltskin-media-devices capability")

    server = socketserver.TCPServer(("127.0.0.1", 0), _MediaProbeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"

    def run_eval(extra_args: list[str], js: str, *, grant_permissions: list[str] | None = None):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(binary), headless=True, args=extra_args)
            try:
                ctx = browser.new_context()
                if grant_permissions:
                    ctx.grant_permissions(grant_permissions, origin=f"http://127.0.0.1:{port}")
                page = ctx.new_page()
                page.goto(url)
                return page.evaluate(js)
            finally:
                browser.close()

    try:
        # 1. Native mode keeps host devices while preserving hardware-seed quota/battery.
        native_res = run_eval(
            [
                "--moltskin-hardware-seed=12345",
                "--moltskin-media-devices=native",
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ],
            """async () => {
                const s = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
                s.getTracks().forEach(t => t.stop());
                const devs = (await navigator.mediaDevices.enumerateDevices()).map(d => ({
                    kind: d.kind, deviceId: d.deviceId, label: d.label
                }));
                const est = await navigator.storage.estimate();
                return { devs, quota: est.quota };
            }""",
        )
        assert any("fake" in d["label"].lower() for d in native_res["devs"])
        assert native_res["quota"] > 100 * (1024 ** 3)

        # 2. Windows virtual mode: default/communications/concrete + track alignment + #178 strict kind scoping.
        win_res = run_eval(
            [
                "--moltskin-hardware-seed=54321",
                "--moltskin-platform=windows:10.0.0:x86_64",
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ],
            """async () => {
                const defStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
                const defAudio = {
                    label: defStream.getAudioTracks()[0].label,
                    settingsId: defStream.getAudioTracks()[0].getSettings().deviceId,
                    settingsGroup: defStream.getAudioTracks()[0].getSettings().groupId,
                    capsId: defStream.getAudioTracks()[0].getCapabilities().deviceId,
                };
                const defVideo = {
                    label: defStream.getVideoTracks()[0].label,
                    settingsId: defStream.getVideoTracks()[0].getSettings().deviceId,
                    settingsGroup: defStream.getVideoTracks()[0].getSettings().groupId,
                    capsId: defStream.getVideoTracks()[0].getCapabilities().deviceId,
                };
                defStream.getTracks().forEach(t => t.stop());

                const priv = await navigator.mediaDevices.enumerateDevices();
                const concreteMic = priv.find(
                    d => d.kind === 'audioinput' && d.deviceId !== 'default' && d.deviceId !== 'communications'
                );
                const cam = priv.find(d => d.kind === 'videoinput');
                const concreteSpk = priv.find(
                    d => d.kind === 'audiooutput' && d.deviceId !== 'default' && d.deviceId !== 'communications'
                );
                const camCaps = typeof cam.getCapabilities === 'function' ? cam.getCapabilities() : {};

                const exactStream = await navigator.mediaDevices.getUserMedia({
                    audio: { deviceId: { exact: concreteMic.deviceId }, groupId: { exact: concreteMic.groupId } },
                    video: { deviceId: { exact: cam.deviceId }, groupId: { exact: cam.groupId } },
                });
                const micTrack = exactStream.getAudioTracks()[0];
                const exactBefore = {
                    label: micTrack.label,
                    id: micTrack.getSettings().deviceId,
                    capId: micTrack.getCapabilities().deviceId,
                };
                await micTrack.applyConstraints({ echoCancellation: false });
                const exactAfterApply = micTrack.getSettings().deviceId;
                const cloneTrack = micTrack.clone();
                const cloneId = cloneTrack.getSettings().deviceId;
                cloneTrack.stop();
                exactStream.getTracks().forEach(t => t.stop());

                async function tryGum(c) {
                    try {
                        const st = await navigator.mediaDevices.getUserMedia(c);
                        st.getTracks().forEach(t => t.stop());
                        return 'OK';
                    } catch (e) {
                        return e.name;
                    }
                }
                const wrongKindErrors = {
                    audioWithCamId: await tryGum({ audio: { deviceId: { exact: cam.deviceId } } }),
                    videoWithMicId: await tryGum({ video: { deviceId: { exact: concreteMic.deviceId } } }),
                    videoWithDefault: await tryGum({ video: { deviceId: { exact: 'default' } } }),
                    audioWithCamGroup: await tryGum({ audio: { groupId: { exact: cam.groupId } } }),
                    videoWithMicGroup: await tryGum({ video: { groupId: { exact: concreteMic.groupId } } }),
                    audioWithSpkId: await tryGum({ audio: { deviceId: { exact: concreteSpk.deviceId } } }),
                    bogusExactWithValidIdeal: await tryGum({
                        audio: { deviceId: { exact: '0'.repeat(64), ideal: concreteMic.deviceId } },
                    }),
                };

                const audioEl = document.createElement('audio');
                await audioEl.setSinkId(concreteSpk.deviceId);
                const sinkConcrete = audioEl.sinkId;
                await audioEl.setSinkId('default');
                const sinkDefault = audioEl.sinkId;
                await audioEl.setSinkId('communications');
                const sinkComm = audioEl.sinkId;
                let wrongSinkErr = 'OK';
                try {
                    await audioEl.setSinkId(concreteMic.deviceId);
                } catch (e) {
                    wrongSinkErr = e.name;
                }

                const canvasTrack = document.getElementById('c').captureStream(10).getVideoTracks()[0];
                const canvasLabel = canvasTrack.label;
                canvasTrack.stop();

                return {
                    defAudio, defVideo, camCaps, exactBefore, exactAfterApply, cloneId,
                    wrongKindErrors, sinkConcrete, sinkDefault, sinkComm, wrongSinkErr, canvasLabel,
                    micId: concreteMic.deviceId, camId: cam.deviceId, spkId: concreteSpk.deviceId,
                    audioGroup: concreteMic.groupId, videoGroup: cam.groupId,
                };
            }""",
        )
        assert win_res["defAudio"] == {
            "label": "Default - Microphone (Realtek(R) Audio)",
            "settingsId": "default",
            "settingsGroup": win_res["audioGroup"],
            "capsId": "default",
        }
        assert win_res["defVideo"] == {
            "label": "HD WebCam",
            "settingsId": win_res["camId"],
            "settingsGroup": win_res["videoGroup"],
            "capsId": win_res["camId"],
        }
        assert win_res["camCaps"].get("deviceId") == win_res["camId"]
        assert "width" in win_res["camCaps"]
        assert win_res["exactBefore"] == {
            "label": "Microphone (Realtek(R) Audio)",
            "id": win_res["micId"],
            "capId": win_res["micId"],
        }
        assert win_res["exactAfterApply"] == win_res["micId"]
        assert win_res["cloneId"] == win_res["micId"]
        for key, err in win_res["wrongKindErrors"].items():
            assert err == "OverconstrainedError", f"{key} returned {err}"
        assert win_res["sinkConcrete"] == win_res["spkId"]
        assert win_res["sinkDefault"] == "default"
        assert win_res["sinkComm"] == "communications"
        assert win_res["wrongSinkErr"] == "NotFoundError"
        assert win_res["canvasLabel"] != "HD WebCam"

        # 3. macOS desktop chassis never fabricates FaceTime HD Camera or Windows communications.
        mac_desk = run_eval(
            [
                "--moltskin-hardware-seed=77777",
                "--moltskin-platform=macos:15.5.0:arm64",
                "--moltskin-media-devices=virtual:desktop",
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ],
            """async () => {
                const s = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
                const camLabel = s.getVideoTracks()[0].label;
                s.getTracks().forEach(t => t.stop());
                const devs = (await navigator.mediaDevices.enumerateDevices()).map(d => ({
                    kind: d.kind, deviceId: d.deviceId, label: d.label
                }));
                let commErr = 'OK';
                try {
                    const c = await navigator.mediaDevices.getUserMedia({
                        audio: { deviceId: { exact: 'communications' } },
                    });
                    c.getTracks().forEach(t => t.stop());
                } catch (e) {
                    commErr = e.name;
                }
                return { devs, camLabel, commErr };
            }""",
        )
        assert [(d["kind"], d["label"]) for d in mac_desk["devs"]] == [
            ("audioinput", "Default - External Microphone"),
            ("audioinput", "External Microphone"),
            ("videoinput", "USB HD Camera"),
            ("audiooutput", "Default - Mac mini Speakers (Built-in)"),
            ("audiooutput", "Mac mini Speakers (Built-in)"),
        ]
        assert mac_desk["camLabel"] == "USB HD Camera"
        assert mac_desk["commErr"] == "OverconstrainedError"

        # 4. Partial microphone-only permission keeps videoinput unprivileged (blank).
        partial = run_eval(
            [
                "--moltskin-hardware-seed=54321",
                "--moltskin-platform=windows:10.0.0:x86_64",
                "--use-fake-device-for-media-stream",
            ],
            """async () => (await navigator.mediaDevices.enumerateDevices()).map(d => ({
                kind: d.kind, deviceId: d.deviceId, label: d.label
            }))""",
            grant_permissions=["microphone"],
        )
        assert [d for d in partial if d["kind"] == "videoinput"] == [
            {"kind": "videoinput", "deviceId": "", "label": ""}
        ]
        assert [d["deviceId"] for d in partial if d["kind"] == "audioinput"][0] == "default"
    finally:
        server.shutdown()
