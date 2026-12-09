import asyncio
import math
import os
import struct
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import watchfrog


class FakeNotifier:
    def __init__(self):
        self.messages = []
        self.audio_clips = []

    def enqueue(self, message, audio_clip=None):
        self.messages.append(message)
        self.audio_clips.append(audio_clip)


def monitor_config():
    return watchfrog.MonitorConfig(
        silence_seconds=5.0,
        reception_outage_seconds=600.0,
        silence_threshold_db=-60.0,
        recovery_seconds=0.5,
        reconnect_delay_seconds=1.0,
        audio_clip_enabled=True,
        audio_clip_pre_seconds=10.0,
        audio_clip_post_seconds=5.0,
        audio_clip_max_outage_seconds=180.0,
        timezone=ZoneInfo("Europe/Berlin"),
        notify_recovery=True,
        startup_message=False,
        ffmpeg_path="ffmpeg",
        sample_rate=8000,
    )


def stream_config(
    name="Example Stream",
    silence_seconds=5.0,
    reception_outage_seconds=600.0,
    recovery_seconds=0.5,
    reconnect_delay_seconds=1.0,
    silence_slots=(),
):
    return watchfrog.StreamConfig(
        name=name,
        url="https://example.test/stream.m3u",
        silence_seconds=silence_seconds,
        reception_outage_seconds=reception_outage_seconds,
        recovery_seconds=recovery_seconds,
        reconnect_delay_seconds=reconnect_delay_seconds,
        silence_slots=silence_slots,
    )


class PcmTests(unittest.TestCase):
    def test_digital_silence(self):
        self.assertEqual(watchfrog.pcm_dbfs(b"\x00" * 3200), -math.inf)

    def test_known_level(self):
        samples = struct.pack("<hh", 1000, 1000) * 800
        expected = 20 * math.log10(1000 / 32768)
        self.assertAlmostEqual(watchfrog.pcm_dbfs(samples), expected, places=5)

    def test_opposite_phase_channels_do_not_cancel(self):
        samples = struct.pack("<hh", 1000, -1000) * 800
        expected = 20 * math.log10(1000 / 32768)
        self.assertAlmostEqual(watchfrog.pcm_dbfs(samples), expected, places=5)

    def test_either_channel_can_prevent_silence(self):
        expected = 20 * math.log10(1000 / 32768)
        for left, right in ((1000, 0), (0, 1000)):
            with self.subTest(left=left, right=right):
                samples = struct.pack("<hh", left, right) * 800
                self.assertAlmostEqual(watchfrog.pcm_dbfs(samples), expected, places=5)

    def test_incomplete_stereo_frame_is_rejected(self):
        with self.assertRaises(ValueError):
            watchfrog.pcm_dbfs(struct.pack("<h", 1000))


class HealthcheckTests(unittest.TestCase):
    def test_healthcheck_uses_get(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"OK"

        with patch(
            "watchfrog.urllib.request.urlopen",
            return_value=FakeResponse(),
        ) as urlopen:
            watchfrog.send_healthcheck_ping("https://hc-ping.com/example")

        self.assertEqual(urlopen.call_args.args[0].get_method(), "GET")

    def test_invalid_healthcheck_url_is_rejected(self):
        with self.assertRaises(ValueError):
            watchfrog.send_healthcheck_ping("not-a-url")


class TelegramAudioTests(unittest.TestCase):
    def test_encoder_uses_configured_bitrate(self):
        with tempfile.TemporaryDirectory() as directory:
            pcm = Path(directory) / "clip.pcm"
            pcm.write_bytes(b"\x00" * 4)
            pcm.with_suffix(".mp3").write_bytes(b"mp3")
            for rate, output_rate in ((48000, 48000), (8000, 48000), (44100, 44100)):
                with self.subTest(rate=rate):
                    clip = watchfrog.AudioClip(
                        pcm_path=pcm, duration_seconds=0.1,
                        stream_name="Example", sample_rate=rate,
                        audio_clip_bitrate_kbps=192,
                    )
                    with patch("watchfrog.subprocess.run") as run:
                        run.return_value.returncode = 0
                        watchfrog.encode_audio_clip(clip, "ffmpeg")
                    args = run.call_args.args[0]
                    self.assertEqual(args[args.index("-b:a") + 1], "192k")
                    self.assertEqual(args[args.index("-ar") + 1], str(rate))
                    self.assertEqual(args[args.index("-ar", args.index("-i")) + 1], str(output_rate))

    def test_audio_is_uploaded_as_multipart_mp3(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"ok": true}'

        with tempfile.TemporaryDirectory() as directory:
            audio_path = Path(directory) / "clip.mp3"
            audio_path.write_bytes(b"example-mp3")
            with patch(
                "watchfrog.urllib.request.urlopen",
                return_value=FakeResponse(),
            ) as urlopen:
                watchfrog.telegram_audio_api(
                    "token",
                    "chat",
                    "Audio clip: Example Stream",
                    audio_path,
                    duration_seconds=15.0,
                    title="Example Stream outage",
                )

        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/sendAudio"))
        self.assertIn("multipart/form-data", request.get_header("Content-type"))
        self.assertIn(b'name="chat_id"', request.data)
        self.assertIn(b'name="audio"', request.data)
        self.assertIn(b"example-mp3", request.data)


class NotifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_messages_retry_until_delivered_in_order(self):
        attempts = []
        delivered = []

        def fake_telegram_api(_token, _method, parameters):
            message = parameters["text"]
            attempts.append(message)
            if message == "detection" and attempts.count(message) <= 6:
                raise RuntimeError("Telegram is unreachable")
            delivered.append(message)
            return {"ok": True}

        notifier = watchfrog.Notifier(
            watchfrog.TelegramConfig("token", "chat")
        )
        with (
            patch("watchfrog.telegram_api", side_effect=fake_telegram_api),
            patch("watchfrog.asyncio.sleep", new_callable=AsyncMock),
        ):
            notifier.start()
            notifier.enqueue("detection")
            notifier.enqueue("recovery")
            await asyncio.wait_for(notifier.queue.join(), timeout=1.0)
            await notifier.stop()

        self.assertEqual(attempts.count("detection"), 7)
        self.assertEqual(delivered, ["detection", "recovery"])

    async def test_recovery_text_is_sent_before_additional_audio(self):
        deliveries = []
        with tempfile.TemporaryDirectory() as directory:
            pcm_path = Path(directory) / "clip.pcm"
            mp3_path = Path(directory) / "clip.mp3"
            pcm_path.write_bytes(b"pcm")
            mp3_path.write_bytes(b"mp3")
            clip = watchfrog.AudioClip(
                pcm_path=pcm_path,
                duration_seconds=15.0,
                stream_name="Example Stream",
                sample_rate=8000,
            )

            def fake_message(_token, _method, parameters):
                deliveries.append(("text", parameters["text"]))
                return {"ok": True}

            def fake_audio(*_args, **_kwargs):
                deliveries.append(("audio", "Example Stream"))
                return {"ok": True}

            notifier = watchfrog.Notifier(
                watchfrog.TelegramConfig("token", "chat")
            )
            with (
                patch("watchfrog.telegram_api", side_effect=fake_message),
                patch("watchfrog.telegram_audio_api", side_effect=fake_audio),
                patch("watchfrog.encode_audio_clip", return_value=mp3_path),
                patch("watchfrog.asyncio.sleep", new_callable=AsyncMock),
            ):
                notifier.start()
                notifier.enqueue("recovery", clip)
                await asyncio.wait_for(notifier.queue.join(), timeout=1.0)
                await notifier.stop()

        self.assertEqual(
            deliveries,
            [("text", "recovery"), ("audio", "Example Stream")],
        )


class StreamStateTests(unittest.TestCase):
    def test_no_reception_does_not_alert(self):
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(), monitor_config(), notifier
        )
        state.reset_silence_candidate()
        self.assertEqual(notifier.messages, [])

    def test_received_silence_alerts_and_sound_recovers(self):
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(), monitor_config(), notifier
        )
        for _ in range(49):
            state.observe_silence(0.1)
        self.assertEqual(notifier.messages, [])
        state.observe_silence(0.1)
        self.assertIn("WatchFrog – Audio silence detected", notifier.messages[0])
        self.assertIn("Duration below threshold:", notifier.messages[0])
        self.assertIn("Reason:", notifier.messages[0])

        for _ in range(5):
            state.observe_sound(0.1)
        self.assertIn("WatchFrog – Audio recovered", notifier.messages[1])
        self.assertIn("Outage duration:", notifier.messages[1])

    def test_reception_gap_resets_partial_silence(self):
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(), monitor_config(), notifier
        )
        for _ in range(20):
            state.observe_silence(0.1)
        state.reset_silence_candidate()
        for _ in range(20):
            state.observe_silence(0.1)
        self.assertEqual(notifier.messages, [])

    def test_reception_outage_alerts_and_recovers(self):
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(reception_outage_seconds=600.0),
            monitor_config(),
            notifier,
        )
        with patch("watchfrog.time.monotonic", return_value=100.0):
            state.mark_reception_missing()
        with patch("watchfrog.time.monotonic", return_value=699.9):
            state.check_reception_outage()
        self.assertEqual(notifier.messages, [])

        with patch("watchfrog.time.monotonic", return_value=700.0):
            state.check_reception_outage()
        self.assertEqual(len(notifier.messages), 1)
        self.assertIn("WatchFrog – Stream reception lost", notifier.messages[0])
        self.assertIn("10 min 00 s", notifier.messages[0])
        with patch("watchfrog.time.monotonic", return_value=800.0):
            state.check_reception_outage()
        self.assertEqual(len(notifier.messages), 1)

        with patch("watchfrog.time.monotonic", return_value=805.0):
            state.observe_pcm()
        self.assertEqual(len(notifier.messages), 2)
        self.assertIn(
            "WatchFrog – Stream reception recovered",
            notifier.messages[1],
        )

    def test_per_stream_times_are_used(self):
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(silence_seconds=1.0, recovery_seconds=1.0),
            monitor_config(),
            notifier,
        )
        for _ in range(10):
            state.observe_silence(0.1)
        self.assertEqual(len(notifier.messages), 1)
        for _ in range(9):
            state.observe_sound(0.1)
        self.assertEqual(len(notifier.messages), 1)
        state.observe_sound(0.1)
        self.assertEqual(len(notifier.messages), 2)

    def test_recovery_clip_contains_pre_roll_outage_and_post_roll(self):
        notifier = FakeNotifier()
        config = replace(
            monitor_config(),
            audio_clip_pre_seconds=0.2,
            audio_clip_post_seconds=0.2,
            audio_clip_max_outage_seconds=0.2,
        )
        state = watchfrog.StreamState(
            stream_config(silence_seconds=0.2, recovery_seconds=0.2),
            config,
            notifier,
        )
        sound_before = b"A" * 3200
        silence = b"B" * 3200
        sound_after = b"C" * 3200
        state.observe_sound(0.1, sound_before)
        state.observe_sound(0.1, sound_before)
        state.observe_silence(0.1, silence)
        state.observe_silence(0.1, silence)
        state.observe_sound(0.1, sound_after)
        state.observe_sound(0.1, sound_after)

        clip = notifier.audio_clips[1]
        self.assertIsNotNone(clip)
        assert clip is not None
        try:
            self.assertEqual(
                clip.pcm_path.read_bytes(),
                sound_before * 2 + silence * 2 + sound_after * 2,
            )
            self.assertAlmostEqual(clip.duration_seconds, 0.6)
        finally:
            clip.pcm_path.unlink(missing_ok=True)
        self.assertIn("WatchFrog – Audio recovered", notifier.messages[1])

    def test_outage_over_three_minutes_keeps_text_but_omits_audio(self):
        notifier = FakeNotifier()
        config = replace(
            monitor_config(),
            audio_clip_pre_seconds=0.1,
            audio_clip_post_seconds=0.1,
            audio_clip_max_outage_seconds=0.2,
        )
        state = watchfrog.StreamState(
            stream_config(silence_seconds=0.1, recovery_seconds=0.1),
            config,
            notifier,
        )
        chunk = b"\x00\x00" * 800
        for _ in range(3):
            state.observe_silence(0.1, chunk)
        state.observe_sound(0.1, chunk)

        self.assertEqual(len(notifier.messages), 2)
        self.assertIsNone(notifier.audio_clips[1])
        self.assertIn("Audio clip omitted", notifier.messages[1])

    def test_scheduled_silence_time_is_used(self):
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 8, 10, 12, 0, tzinfo=tz)

        slot = watchfrog.SilenceSlot(
            days=frozenset({0}),
            start_minute=8 * 60,
            end_minute=18 * 60,
            silence_seconds=1.0,
        )
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(silence_seconds=5.0, silence_slots=(slot,)),
            monitor_config(),
            notifier,
        )
        with patch("watchfrog.datetime", FixedDateTime):
            for _ in range(10):
                state.observe_silence(0.1)
        self.assertEqual(len(notifier.messages), 1)
        self.assertIn("1.0 seconds", notifier.messages[0])

    def test_slot_change_applies_to_accumulated_silence(self):
        class MovingDateTime(datetime):
            current_hour = 7

            @classmethod
            def now(cls, tz=None):
                return cls(2026, 8, 10, cls.current_hour, 0, tzinfo=tz)

        slot = watchfrog.SilenceSlot(
            days=frozenset({0}),
            start_minute=8 * 60,
            end_minute=18 * 60,
            silence_seconds=1.0,
        )
        notifier = FakeNotifier()
        state = watchfrog.StreamState(
            stream_config(silence_seconds=5.0, silence_slots=(slot,)),
            monitor_config(),
            notifier,
        )
        with patch("watchfrog.datetime", MovingDateTime):
            for _ in range(20):
                state.observe_silence(0.1)
            self.assertEqual(notifier.messages, [])
            MovingDateTime.current_hour = 8
            state.observe_silence(0.1)
        self.assertEqual(len(notifier.messages), 1)
        self.assertIn("1.0 seconds", notifier.messages[0])


class SilenceSlotTests(unittest.TestCase):
    def test_cross_midnight_slot_uses_start_day(self):
        slot = watchfrog.SilenceSlot(
            days=frozenset({0}),
            start_minute=22 * 60,
            end_minute=6 * 60,
            silence_seconds=10.0,
        )
        self.assertTrue(slot.matches(datetime(2026, 8, 10, 23, 0)))
        self.assertTrue(slot.matches(datetime(2026, 8, 11, 5, 59)))
        self.assertFalse(slot.matches(datetime(2026, 8, 11, 6, 0)))
        self.assertFalse(slot.matches(datetime(2026, 8, 9, 23, 0)))

    def test_stream_falls_back_outside_slot(self):
        slot = watchfrog.SilenceSlot(
            days=frozenset({0}),
            start_minute=8 * 60,
            end_minute=18 * 60,
            silence_seconds=10.0,
        )
        stream = stream_config(silence_seconds=5.0, silence_slots=(slot,))
        self.assertEqual(
            stream.silence_seconds_at(datetime(2026, 8, 10, 12, 0)),
            10.0,
        )
        self.assertEqual(
            stream.silence_seconds_at(datetime(2026, 8, 10, 20, 0)),
            5.0,
        )


class ConfigTests(unittest.TestCase):
    def test_example_config_loads(self):
        config = watchfrog.load_config(
            Path(__file__).parents[1] / "config.example.toml"
        )
        self.assertEqual(len(config.streams), 1)
        self.assertEqual(config.streams["Example Stream"].silence_seconds, 5.0)
        self.assertEqual(
            config.streams["Example Stream"].reception_outage_seconds,
            600.0,
        )
        self.assertFalse(config.telegram.enabled)
        self.assertTrue(config.monitor.audio_clip_enabled)
        self.assertEqual(config.monitor.audio_clip_max_outage_seconds, 180.0)
        self.assertEqual(config.monitor.sample_rate, 48000)
        self.assertEqual(config.monitor.audio_clip_bitrate_kbps, 128)

    def test_audio_quality_defaults_and_overrides(self):
        source = Path(__file__).parents[1] / "config.example.toml"
        example = source.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(example.replace("sample_rate = 48000", "").replace("audio_clip_bitrate_kbps = 128", ""), encoding="utf-8")
            config = watchfrog.load_config(path)
            self.assertEqual(config.monitor.sample_rate, 48000)
            self.assertEqual(config.monitor.audio_clip_bitrate_kbps, 128)
            path.write_text(example.replace("sample_rate = 48000", "sample_rate = 8000").replace("audio_clip_bitrate_kbps = 128", "audio_clip_bitrate_kbps = 192"), encoding="utf-8")
            config = watchfrog.load_config(path)
            self.assertEqual(config.monitor.sample_rate, 8000)
            self.assertEqual(config.monitor.audio_clip_bitrate_kbps, 192)
            path.write_text(example.replace("audio_clip_bitrate_kbps = 128", "audio_clip_bitrate_kbps = 123"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "audio_clip_bitrate_kbps"):
                watchfrog.load_config(path)

    def test_stream_overrides_inherit_defaults(self):
        source = Path(__file__).parents[1] / "config.example.toml"
        text = source.read_text(encoding="utf-8")
        text += (
            '\n[stream_overrides."Example Stream"]\n'
            "silence_seconds = 8.0\n"
            "reception_outage_seconds = 900.0\n"
            "recovery_seconds = 1.5\n"
            '\n[[stream_overrides."Example Stream".silence_slots]]\n'
            'days = ["mon", "tue", "wed", "thu", "fri"]\n'
            'start = "08:00"\n'
            'end = "18:00"\n'
            "silence_seconds = 15.0\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(text, encoding="utf-8")
            config = watchfrog.load_config(path)
        self.assertEqual(config.streams["Example Stream"].silence_seconds, 8.0)
        self.assertEqual(
            config.streams["Example Stream"].reception_outage_seconds,
            900.0,
        )
        self.assertEqual(config.streams["Example Stream"].recovery_seconds, 1.5)
        self.assertEqual(len(config.streams["Example Stream"].silence_slots), 1)
        self.assertEqual(
            config.streams["Example Stream"].silence_slots[0].silence_seconds,
            15.0,
        )
        self.assertEqual(
            config.streams["Example Stream"].reconnect_delay_seconds,
            1.0,
        )

    def test_unknown_override_is_rejected(self):
        source = Path(__file__).parents[1] / "config.example.toml"
        text = source.read_text(encoding="utf-8")
        text += '\n[stream_overrides."Unknown"]\nsilence_seconds = 8.0\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unknown streams"):
                watchfrog.load_config(path)

    def test_overlapping_silence_slots_are_rejected(self):
        source = Path(__file__).parents[1] / "config.example.toml"
        text = source.read_text(encoding="utf-8")
        text += (
            '\n[[stream_overrides."Example Stream".silence_slots]]\n'
            'days = ["mon"]\nstart = "22:00"\nend = "06:00"\n'
            "silence_seconds = 10.0\n"
            '\n[[stream_overrides."Example Stream".silence_slots]]\n'
            'days = ["tue"]\nstart = "05:00"\nend = "07:00"\n'
            "silence_seconds = 20.0\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "overlaps"):
                watchfrog.load_config(path)

    def test_default_path_uses_watchfrog_name(self):
        with patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": "/tmp/example", "WATCHFROG_CONFIG": ""},
        ):
            path = watchfrog.default_config_path()
        self.assertEqual(path, Path("/tmp/example/watchfrog/config.toml"))

if __name__ == "__main__":
    unittest.main()
