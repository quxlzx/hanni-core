from __future__ import annotations
import unittest
from hanni.speech.microphone import MicrophoneCapture, resolve_device

class _FakeStream:

    def __init__(self, *, callback, blocksize, **kwargs):
        self.callback = callback
        self.blocksize = blocksize

    def __enter__(self):
        for value in (1, 2, 3):
            self.callback(bytes([value, 0]) * self.blocksize, self.blocksize, None, None)
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

class _FakeBackend:
    RawInputStream = _FakeStream

class MicrophoneTests(unittest.TestCase):

    def test_resolve_device(self) -> None:
        self.assertIsNone(resolve_device('default'))
        self.assertEqual(resolve_device('7'), 7)
        self.assertEqual(resolve_device('USB Mic'), 'USB Mic')

    def test_capture_yields_pcm_chunks(self) -> None:
        times = iter([1.0, 1.032, 1.064])
        capture = MicrophoneCapture(sample_rate=16000, channels=1, block_samples=512, backend=_FakeBackend(), clock=lambda: next(times))
        chunks = list(capture.chunks(max_chunks=3))
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0].sample_count, 512)
        self.assertEqual(chunks[0].captured_at, 1.0)


class SounddeviceLoaderTests(unittest.TestCase):
    """H43: installation advice only for a missing package; backend faults
    report unavailability and preserve the cause; a stub import returns it."""

    def setUp(self):
        import builtins
        from hanni.speech import microphone as mic
        self.mic = mic
        self.real_import = builtins.__import__
        import sys
        self.saved_stub = sys.modules.pop('sounddevice', None)

    def tearDown(self):
        import builtins, sys
        builtins.__import__ = self.real_import
        sys.modules.pop('sounddevice', None)
        if self.saved_stub is not None:
            sys.modules['sounddevice'] = self.saved_stub

    def _raise_on_import(self, error):
        import builtins, sys
        real = self.real_import

        def fake(name, *args, **kwargs):
            if name == 'sounddevice':
                raise error
            return real(name, *args, **kwargs)

        builtins.__import__ = fake
        sys.modules.pop('sounddevice', None)

    def test_missing_package_gives_install_advice(self):
        self._raise_on_import(ImportError('no module named sounddevice'))
        with self.assertRaises(self.mic.SpeechDependencyError) as caught:
            self.mic._sounddevice()
        self.assertIn('not installed', str(caught.exception))

    def test_missing_library_reports_backend_and_cause(self):
        self._raise_on_import(OSError('PortAudio library not found'))
        with self.assertRaises(self.mic.SpeechDependencyError) as caught:
            self.mic._sounddevice()
        message = str(caught.exception)
        self.assertIn('backend is unavailable', message)
        self.assertIn('PortAudio library not found', message)
        self.assertNotIn('not installed', message)

    def test_initialization_failure_reports_backend_and_cause(self):
        self._raise_on_import(RuntimeError('Error initializing PortAudio: no server'))
        with self.assertRaises(self.mic.SpeechDependencyError) as caught:
            self.mic._sounddevice()
        message = str(caught.exception)
        self.assertIn('backend is unavailable', message)
        self.assertIn('no server', message)
        self.assertNotIn('not installed', message)

    def test_successful_import_returns_the_module(self):
        import sys
        import types
        stub = types.SimpleNamespace(query_devices=lambda: [])
        sys.modules['sounddevice'] = stub
        self.assertIs(self.mic._sounddevice(), stub)
