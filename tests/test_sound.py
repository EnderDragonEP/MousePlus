import unittest
from unittest import mock

from mouseplus import sound
from mouseplus.config import SOUND_TEXTS
from mouseplus.sound import MIN_GAP, RATE, SOUNDS, TAKES, ClickPlayer, pcm, samples


class SamplesTest(unittest.TestCase):
    def test_every_sound_is_a_short_click_that_fades_out(self):
        for name in SOUNDS:
            with self.subTest(name):
                wave = samples(name, 1.0)
                self.assertLess(len(wave) / RATE, 0.05)                      # shorter than 50 ms
                self.assertLessEqual(max(map(abs, wave)), 32767)
                self.assertGreater(max(map(abs, wave)), 10000)               # full volume is clearly heard
                early, late = wave[:len(wave) // 4], wave[-len(wave) // 4:]
                self.assertGreater(max(map(abs, early)), 10 * max(map(abs, late)))  # the energy is at the start
                self.assertEqual((wave[0], wave[-1]), (0, 0))                # it starts and ends in silence: no pop

    def test_no_thump(self):
        """No low end or offset that pushes the speaker one way and back again: that's heard as a pop."""
        for name in SOUNDS:
            for take in range(TAKES):
                with self.subTest(name, take=take):
                    wave = samples(name, 1.0, take)
                    peak = max(map(abs, wave))
                    self.assertLess(abs(sum(wave)) / len(wave) / peak, 0.01)  # no offset
                    push = most = 0
                    for value in wave:
                        push += value
                        most = max(most, abs(push))
                    self.assertLess(most / RATE / peak, 2.5e-4)  # the cone barely moves off center

    def test_no_take_crackles(self):
        """Nothing harsh: no jump between two samples anywhere near full swing, in any take."""
        for name in SOUNDS:
            for take in range(TAKES):
                with self.subTest(name, take=take):
                    wave = samples(name, 1.0, take)
                    jump = max(abs(b - a) for a, b in zip(wave, wave[1:]))
                    self.assertLess(jump, 0.55 * max(map(abs, wave)))

    def test_takes_are_about_as_loud_as_each_other(self):
        for name in SOUNDS:
            with self.subTest(name):
                peaks = [max(map(abs, samples(name, 1.0, take))) for take in range(TAKES)]
                self.assertGreater(min(peaks), 0.85 * max(peaks))

    def test_volume_scales_the_level_and_zero_is_silent(self):
        full, half = samples("click", 1.0), samples("click", 0.5)
        self.assertAlmostEqual(max(map(abs, half)) / max(map(abs, full)), 0.25, delta=0.01)  # the slider is squared
        self.assertFalse(any(samples("click", 0.0)))

    def test_takes_differ_a_little_and_stay_the_same_each_time(self):
        takes = [samples("click", 1.0, take) for take in range(TAKES)]
        self.assertEqual(len({tuple(take) for take in takes}), TAKES)
        self.assertEqual(samples("click", 1.0, 2), takes[2])

    def test_pcm_is_16_bit(self):
        self.assertEqual(len(pcm("tick", 1.0)), 2 * len(samples("tick", 1.0)))

    def test_every_sound_has_a_name_in_the_settings(self):
        self.assertEqual(set(SOUND_TEXTS), set(SOUNDS))


class PlayerTest(unittest.TestCase):
    """The player's own rules, with the audio device replaced."""

    def setUp(self):
        self.played = []
        self.player = ClickPlayer("click", 0.5)
        self.player._play = lambda: self.played.append(self.now)
        self.now = 0.0
        clock = mock.patch.object(sound.time, "perf_counter", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.addCleanup(self.player.close)

    def click(self, at: float):
        """Ask for a click at a time and let the player thread handle it."""
        self.now = at
        self.player.click()
        for _ in range(2000):
            if not self.player._wanted.is_set() and not self.player._pending:
                break
            sound.time.sleep(0.001)

    def test_clicks_too_close_together_are_dropped(self):
        for at in (1.0, 1.0 + MIN_GAP / 2, 1.0 + MIN_GAP * 1.5):
            self.click(at)
        self.assertEqual(self.played, [1.0, 1.0 + MIN_GAP * 1.5])

    def test_volume_zero_plays_nothing(self):
        self.player.configure("click", 0.0)
        self.click(1.0)
        self.assertEqual(self.played, [])
        self.player.configure("thock", 0.3)
        self.click(2.0)
        self.assertEqual(self.played, [2.0])


class FakeDevice:
    """Stands in for winmm: hands out numbered streams and records what the player does with them."""

    def __init__(self):
        self.calls, self.writes, self.closed, self.opened = [], [], [], 0

    def __getattr__(self, name):
        def call(*args):
            self.calls.append(name)
            if name == "waveOutOpen":
                self.opened += 1
                args[0]._obj.value = self.opened
            elif name == "waveOutWrite":
                self.writes.append((args[0].value, args[1]._obj))
            elif name == "waveOutClose":
                self.closed.append(args[0].value)
            return 0
        return call

    def written(self, stream) -> list:
        """The headers written to one stream."""
        return [header for handle, header in self.writes if stream is not None and handle == stream.value]


class QueueTest(unittest.TestCase):
    """A click is never cut short by the next one."""

    def setUp(self):
        self.player = ClickPlayer("click", 0.5)
        self.player._winmm = self.device = FakeDevice()
        self.player._takes = [pcm("click", 0.5, take) for take in range(TAKES)]

    def clicks(self) -> list:
        return self.device.written(self.player._device)

    def test_a_click_during_another_follows_it_and_a_third_is_skipped(self):
        for _ in range(3):
            self.player._play()
        self.assertEqual(len(self.clicks()), 2)
        self.assertNotIn("waveOutReset", self.device.calls)

    def test_finished_clicks_make_room(self):
        self.player._play()
        self.player._play()
        self.clicks()[0].dwFlags |= 1  # the device has played the first one
        self.player._play()
        self.assertEqual(len(self.clicks()), 3)
        self.assertEqual(self.device.calls.count("waveOutUnprepareHeader"), 1)
        self.assertNotIn("waveOutReset", self.device.calls)

    def test_takes_play_in_turn(self):
        played = []
        for _ in range(TAKES + 1):
            self.player._play()
            header = self.clicks()[-1]
            played.append(sound.ctypes.string_at(header.lpData, header.dwBufferLength))
            header.dwFlags |= 1
        self.assertEqual(played, [*self.player._takes, self.player._takes[0]])


class KeepAwakeTest(unittest.TestCase):
    """A silent stream keeps the audio output awake while clicks come, so it doesn't pop at each one."""

    def setUp(self):
        self.player = ClickPlayer("click", 0.5)
        self.player._winmm = self.device = FakeDevice()
        self.player._takes = [pcm("click", 0.5, take) for take in range(TAKES)]
        self.now = 100.0
        clock = mock.patch.object(sound.time, "perf_counter", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def click(self):
        self.player._last = self.now
        self.player._play()
        for header in self.device.written(self.player._device):
            header.dwFlags |= 1  # played

    def test_the_first_click_starts_one_looping_stream_of_silence(self):
        self.click()
        self.assertIsNotNone(self.player._awake)
        silence, = self.device.written(self.player._awake[0])
        self.assertTrue(silence.dwFlags & 0x4 and silence.dwFlags & 0x8)  # loops, on its own
        self.assertGreater(silence.dwLoops, 1_000_000)
        self.assertFalse(any(sound.ctypes.string_at(silence.lpData, silence.dwBufferLength)))
        for _ in range(5):
            self.now += 0.05
            self.click()
        self.assertEqual(self.device.opened, 2)  # the clicks' stream and the silent one, once each

    def test_the_output_may_sleep_a_minute_after_the_last_click_and_the_clicks_stream_closes_later(self):
        self.click()
        silent, clicks = self.player._awake[0].value, self.player._device.value
        self.assertAlmostEqual(self.player._until_idle(), sound._KEEP_AWAKE)
        self.now += sound._KEEP_AWAKE
        self.player._rest()
        self.assertIsNone(self.player._awake)
        self.assertEqual(self.device.closed, [silent])
        self.assertAlmostEqual(self.player._until_idle(), sound._IDLE_CLOSE - sound._KEEP_AWAKE)
        self.now += sound._IDLE_CLOSE
        self.player._rest()
        self.assertEqual(self.device.closed, [silent, clicks])
        self.assertIsNone(self.player._until_idle())
        self.click()  # scrolling again wakes it again
        self.assertIsNotNone(self.player._awake)

    def test_nothing_is_left_playing_when_the_player_stops(self):
        self.click()
        self.player._stop_silence()
        self.player._close_device()
        self.assertEqual(sorted(self.device.closed), [1, 2])


if __name__ == "__main__":
    unittest.main()
