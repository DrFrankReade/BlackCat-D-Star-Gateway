"""Offline synthesis and direct mbelib-neo D-STAR encoding for local status."""

import ctypes as c
import functools
import json
import os
from pathlib import Path
import re
import threading
import tomllib


ROOT = Path(__file__).resolve().parent
VERSION = "2.6.15"
TARGET = re.compile(r"(REF|XRF|XLX|DCS)([A-Z0-9]{3}) ([A-Z])")
AMY_MODEL = Path("/opt/piper/en_US-amy-medium.onnx")
VOICE_LOAD_LOCK = threading.Lock()
RADIO_LENGTH_SCALE = 1.25


@functools.cache
def load_amy():
    import onnxruntime
    from piper_tts import PiperVoice
    from piper_tts.config import PiperConfig

    # Leave CPU time for the gateway's 20 ms media clock.
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 2
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    with AMY_MODEL.with_suffix(".onnx.json").open(encoding="utf-8") as source:
        config = PiperConfig.from_dict(json.load(source))
    session = onnxruntime.InferenceSession(str(AMY_MODEL), sess_options=options,
                                           providers=["CPUExecutionProvider"])
    return PiperVoice(session=session, config=config)


class MbeParms(c.Structure):
    # Public struct mbe_parameters, mbelib-neo 2.6.15 mbelib.h.
    _fields_ = [
        ("w0", c.c_float), ("L", c.c_int), ("K", c.c_int), ("Vl", c.c_int * 57),
        ("Ml", c.c_float * 57), ("log2Ml", c.c_float * 57), ("PHIl", c.c_float * 57),
        ("PSIl", c.c_float * 57), ("gamma", c.c_float), ("tonePhase", c.c_uint32),
        ("swn", c.c_int), ("localEnergy", c.c_float), ("amplitudeThreshold", c.c_int),
        ("errorRate", c.c_float), ("errorCountTotal", c.c_int), ("errorCount4", c.c_int),
        ("repeatCount", c.c_int), ("mutingThreshold", c.c_float), ("previousUw", c.c_float * 256),
        ("noiseSeed", c.c_float), ("noiseOverlap", c.c_float * 96),
    ]


class Encoder:
    def __init__(self):
        dll = ROOT / "vendor" / f"mbelib-neo-{VERSION}-windows-x64/bin/mbe-neo.dll"
        lib = self.lib = c.CDLL(str(dll) if os.name == "nt" else "libmbe-neo.so.2")
        lib.mbe_versionString.restype = c.c_char_p
        if lib.mbe_versionString().decode() != VERSION:
            raise ValueError(f"Expected mbelib-neo {VERSION}")
        parm = c.POINTER(MbeParms)
        frame = c.POINTER(c.c_char * 24)
        apis = {
            "mbe_ambe2400EncoderAlloc": ([], c.c_void_p),
            "mbe_ambe2400EncoderFree": ([c.c_void_p], None),
            "mbe_initMbeParms": ([parm, parm, parm], None),
            "mbe_moveMbeParms": ([parm, parm], None),
            "mbe_encodeAmbe2400ParmsShort": ([c.c_void_p, c.POINTER(c.c_int16), c.POINTER(c.c_char), parm, parm], c.c_int),
            "mbe_encodeAmbe3600x2400Frame": ([c.POINTER(c.c_char), frame], c.c_int),
            "mbe_encodeDStarDVData": ([frame, c.POINTER(c.c_ubyte)], c.c_int),
        }
        for name, (args, result) in apis.items():
            func = getattr(lib, name)
            func.argtypes, func.restype = args, result

    def encode(self, pcm):
        # Pad the last 20 ms slot, then flush one silent slot per the upstream API.
        pcm += bytes((-len(pcm) % 320) + 320)
        lib = self.lib
        enc = lib.mbe_ambe2400EncoderAlloc()
        if not enc:
            raise MemoryError("Could not allocate D-STAR encoder")
        try:
            cur, prev, enhanced = MbeParms(), MbeParms(), MbeParms()
            lib.mbe_initMbeParms(cur, prev, enhanced)
            bits, frame, packed = (c.c_char * 49)(), ((c.c_char * 24) * 4)(), (c.c_ubyte * 9)()
            result = bytearray()
            for offset in range(0, len(pcm), 320):
                samples = (c.c_int16 * 160).from_buffer_copy(pcm, offset)
                if (lib.mbe_encodeAmbe2400ParmsShort(enc, samples, bits, cur, prev) < 0
                        or lib.mbe_encodeAmbe3600x2400Frame(bits, frame) < 0
                        or lib.mbe_encodeDStarDVData(frame, packed) < 0):
                    raise RuntimeError("mbelib-neo D-STAR encoding failed")
                result.extend(packed)
                lib.mbe_moveMbeParms(cur, prev)
            return bytes(result)
        finally:
            lib.mbe_ambe2400EncoderFree(enc)


class Speech:
    @classmethod
    def load(cls, path):
        with open(path, "rb") as source:
            return cls(tomllib.load(source))

    def __init__(self, config):
        self.settings = cfg = config["speech"]
        self.messages = config["messages"]
        self.words = config["pronunciation"]
        self.default_target = config["gateway"]["default_link_target"]
        if not TARGET.fullmatch(self.default_target):
            raise ValueError("Invalid gateway.default_link_target")
        for key, size in (("letters", 26), ("modules", 26), ("digits", 10)):
            if len(self.words[key]) != size or not all(isinstance(s, str) and s for s in self.words[key]):
                raise ValueError(f"Invalid pronunciation.{key}")
        for key in ("linked", "bench_suffix", "link_failed", "unlinked", "not_linked", "direct", "gateway_cq"):
            self.messages[key].format(target="test", reason="test")
        if not (0.5 <= cfg["speed"] <= 2 and 0 <= cfg["volume"] <= 100
                and 0 <= cfg["turnaround_ms"] <= 5000):
            raise ValueError("Invalid speech speed, volume or turnaround")
        for key, default in (("character_gap_ms", 0), ("group_gap_ms", 70)):
            if type(cfg.setdefault(key, default)) is not int or not 0 <= cfg[key] <= 2000:
                raise ValueError(f"Invalid speech.{key}")
        self.sender = cfg["sender"].encode("ascii").ljust(8)
        if len(self.sender) != 8 or not self.sender.strip():
            raise ValueError("speech.sender must be 1–8 ASCII characters")
        self.encoder = Encoder() if cfg["enabled"] else None
        self.render = functools.lru_cache(maxsize=64)(self._render)

    def target_words(self, target):
        spoken = []
        if target:
            match = TARGET.fullmatch(target)
            if not match:
                raise ValueError(f"Invalid reflector and module: {target!r}")
            for ch in match[1] + match[2]:
                word = self.words["digits"][int(ch)] if ch.isdigit() else self.words["letters"][ord(ch)-65]
                spoken.append(word)
            spoken.append(self.words["modules"][ord(match[3])-65])
        return spoken

    def message(self, event, target="", reason=""):
        return self.messages[event].format(target=" ".join(self.target_words(target)), reason=reason)

    def phrasing(self, text, target):
        words = self.target_words(target)
        if not words or " ".join(words) not in text:
            return [(0, text)]
        lead, _, tail = text.partition(" ".join(words))
        lead = lead.strip()
        parts = [(0, lead)] if lead else []
        for index, word in enumerate(words):
            gap = "group_gap_ms" if index in (0, 3, 6) else "character_gap_ms"
            if gap == "character_gap_ms" and self.settings[gap] == 0:
                delay, phrase = parts[-1]
                parts[-1] = (delay, phrase + " " + word)
            else:
                parts.append((self.settings[gap] if parts else 0, word))
        tail = tail.lstrip(" .,;:!?")
        if tail:
            parts.append((self.settings["group_gap_ms"], tail))
        return parts

    def _render(self, text, target="", *, max_seconds=30):
        return self.encoder.encode(self.pcm(text, target, max_seconds=max_seconds))

    def pcm(self, text, target="", *, max_seconds=30):
        from piper_tts import SynthesisConfig
        import soxr

        with VOICE_LOAD_LOCK:
            voice = load_amy()
        settings = SynthesisConfig(length_scale=RADIO_LENGTH_SCALE / self.settings["speed"],
                                   volume=self.settings["volume"] / 100)
        pcm = bytearray()
        for gap_ms, phrase in self.phrasing(text, target):
            pcm.extend(bytes(16 * gap_ms))
            for chunk in voice.synthesize(phrase, syn_config=settings):
                samples = soxr.resample(chunk.audio_int16_array, chunk.sample_rate, 8000)
                pcm.extend(samples.astype("<i2", copy=False).tobytes())
                if len(pcm) > 16000 * max_seconds:
                    raise ValueError(f"Status speech must fit in {max_seconds} seconds")
        if not pcm:
            raise ValueError("Speech synthesis produced no audio")
        return bytes(pcm)
