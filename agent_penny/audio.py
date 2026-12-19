import asyncio
import os
import wave
from functools import cache
from io import BytesIO
from pathlib import Path

import logfire
import numpy
import torch
from av import AudioFrame, AudioResampler
from faster_whisper import WhisperModel  # type: ignore[import-untyped]
from loguru import logger
from piper_tts import PiperVoice
from piper_tts.download_voices import download_voice
from silero_vad import VADIterator, load_silero_vad  # type: ignore[import-untyped]


@cache
@logfire.instrument()
def whisper_model() -> WhisperModel:
    return WhisperModel(os.environ["WHISPER_MODEL"], device="cpu", compute_type="int8")


@cache
@logfire.instrument()
def piper_model() -> PiperVoice:
    voice = os.environ.get("PIPER_MODEL", "en_GB-cori-high")
    voice_dir = Path("~/.cache/piper").expanduser()

    if not voice_dir.exists():
        voice_dir.mkdir(parents=True)

    if not (voice_dir / f"{voice}.onnx").exists():
        download_voice(voice, voice_dir)

    return PiperVoice.load(voice_dir / f"{voice}.onnx", download_dir=voice_dir)


def startup():
    # Prime the audio model caches in the background
    asyncio.create_task(asyncio.to_thread(whisper_model))
    asyncio.create_task(asyncio.to_thread(piper_model))


class StreamingTranscriber:
    def __init__(self, sample_rate: int) -> None:
        vad = load_silero_vad(onnx=True)
        self.vad_iterator = VADIterator(vad, sampling_rate=16000)
        self.buffer = BytesIO()
        self.sample_rate = sample_rate
        self.resampler = AudioResampler(format="flt", layout="mono", rate=16000)
        self.vad_remainder = torch.empty(0, dtype=torch.float32)

    def pcm_to_wave(self, pcm: bytes) -> BytesIO:
        wave_buffer = BytesIO()
        with wave.open(wave_buffer, "wb") as f:
            f.setparams((1, 2, self.sample_rate, 0, "NONE", "NONE"))
            f.writeframes(pcm)

        wave_buffer.seek(0)

        return wave_buffer

    async def add_chunk(self, chunk: bytes) -> str | None:
        triggered = self.vad_iterator.triggered
        if chunk:
            pcm = numpy.frombuffer(chunk, dtype="<i2").astype(numpy.int16, copy=False)
            frames = self.resampler.resample(_audio_frame(pcm, "s16", self.sample_rate))
            samples = torch.cat(
                [self.vad_remainder]
                + [torch.from_numpy(frame.to_ndarray().ravel()) for frame in frames]
            )
            complete_samples = samples.numel() // 512 * 512
            self.vad_remainder = samples[complete_samples:].clone()

            for vad_chunk in samples[:complete_samples].reshape(-1, 512):
                vad_result = self.vad_iterator(vad_chunk)
                if self.vad_iterator.triggered:
                    triggered = True
                if vad_result:
                    logger.trace("VAD", vad_result=vad_result)

        if triggered:
            self.buffer.write(chunk)
            return None
        elif self.buffer.tell() > 0:
            return await self.transcribe()
        else:
            return None

    @logfire.instrument()
    async def transcribe(self) -> str | None:
        if self.buffer.tell() == 0:
            return None

        pcm = self.buffer.getvalue()
        self.buffer = BytesIO()

        wave_data = self.pcm_to_wave(pcm)

        with logfire.span("whisper_transcribe"):
            segments, info = await asyncio.to_thread(
                lambda: whisper_model().transcribe(
                    wave_data, language="en", word_timestamps=False
                )
            )

        with logfire.span("collect_segments"):
            segments = await asyncio.to_thread(lambda: list(segments))

        text = "\n".join(s.text for s in segments)

        logger.trace("Transcription", info=info, segments=segments, text=text)

        return text if text else None


def _audio_frame(samples: numpy.ndarray, format: str, sample_rate: int) -> AudioFrame:
    frame = AudioFrame.from_ndarray(
        samples.reshape(1, -1), format=format, layout="mono"
    )
    frame.sample_rate = sample_rate
    return frame


@logfire.instrument()
def text_to_speech(text: str, sample_rate: int = 16000) -> bytes:
    voice = piper_model()
    chunks = [chunk.audio_float_array for chunk in voice.synthesize(text)]
    if not chunks:
        return b""

    samples = numpy.concatenate(chunks)

    frame = _audio_frame(samples, "flt", voice.config.sample_rate)
    resampler = AudioResampler(format="s16", layout="mono", rate=sample_rate)
    frames = resampler.resample(frame) + resampler.resample(None)
    return b"".join(
        frame.to_ndarray().astype("<i2", copy=False).tobytes() for frame in frames
    )
