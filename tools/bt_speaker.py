#!/usr/bin/env python3
"""
bt_speaker.py - envia audio al ALTAVOZ (o al jack) de un DualShock 4 por Bluetooth.

EXPERIMENTAL. Usa reports HID de salida con audio SBC (no es A2DP). Escrito desde hechos
publicados (SensePost Dual-Pod-Shock, wiki GIMX, documentacion de padspeaker y de forks de
DS4Windows); no se copio codigo de terceros. Verificar siempre en hardware.

Requisitos: Linux, libsbc.so.1, pactl y parec, DS4 emparejado por Bluetooth (no por cable),
permiso de escritura en su /dev/hidrawN. Parar antes ds_bridge.py (escriben al mismo mando).

Uso:
  python3 tools/bt_speaker.py check
  python3 tools/bt_speaker.py tone [--profile joint48|dual25] [--rate 32000|16000] [--target speaker|jack]
  python3 tools/bt_speaker.py run  [mismas opciones]   # crea la salida "DS4 Speaker (Bluetooth)"
"""
import argparse
import ctypes
import ctypes.util
import glob
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import zlib

SAMPLES_PER_FRAME = 128            # 16 bloques x 8 subbandas
PCM_PER_FRAME = SAMPLES_PER_FRAME * 2 * 2   # estereo, 16 bits = 512 bytes
PRIME_FRAMES = 20                  # arranque con 20 frames de adelanto
SINK = "ds4bt_speaker"
# Segun la fuente, el altavoz va a 32 kHz (4 ms por frame) o a 16 kHz (8 ms por frame).
# Con 128 muestras por frame se agrupan frames para que cada report dure 16 ms:
#   32 kHz -> 4 frames, report 0x17 (462 B);   16 kHz -> 2 frames, report 0x14 (270 B).
REPORT_IDS = {1: (0x12, 142), 2: (0x14, 270), 4: (0x17, 462)}


def frames_per_report(rate):
    return 4 if rate == 32000 else 2

# mode: 1 dual, 2 stereo, 3 joint; alloc: 0 loudness, 1 snr
PROFILES = {
    "joint48": dict(mode=3, alloc=1, bitpool=48, frame_len=109),
    "dual25": dict(mode=1, alloc=0, bitpool=25, frame_len=112),
}
TARGETS = {"speaker": 0x02, "jack": 0x24}


# ------------------------------------------------------------------ descubrimiento
def find_pad():
    for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            txt = open(h + "/device/uevent").read()
            m = re.search(r"HID_ID=([0-9A-Fa-f]+):([0-9A-Fa-f]+):([0-9A-Fa-f]+)", txt)
            bus, vid, pid = (int(x, 16) for x in m.groups())
        except Exception:
            continue
        if bus == 5 and vid == 0x054C and pid in (0x05C4, 0x09CC):
            u = re.search(r"HID_UNIQ=(\S+)", txt)
            return "/dev/" + os.path.basename(h), (u.group(1) if u else None)
    return None, None


# ------------------------------------------------------------------ reports
def _crc(buf):
    c = zlib.crc32(bytes(buf[:-4]), zlib.crc32(b"\xa2")) & 0xFFFFFFFF
    struct.pack_into("<I", buf, len(buf) - 4, c)
    return bytes(buf)


def control_report(speaker_vol, jack_vol, rgb, armed=True, rate=0):
    """0x11, 78 bytes: arma o desarma el plano de audio y fija volumenes y luz."""
    r = bytearray(78)
    r[0] = 0x11
    r[1] = 0xC0 | min(rate, 16)
    r[2] = 0xA0 if armed else 0x00
    r[3] = 0xF3 if armed else 0xF0
    r[8], r[9], r[10] = rgb
    r[21] = r[22] = jack_vol if armed else 0
    r[24] = speaker_vol if armed else 0
    return _crc(r)


def audio_report(counter, frames, target, rate=0):
    """0x12/0x14/0x17 (1/2/4 frames SBC desde el byte 6); el contador avanza por frame."""
    rid, length = REPORT_IDS[len(frames)]
    r = bytearray(length)
    r[0] = rid
    r[1] = 0x40 | min(rate, 16)
    r[2] = 0xA0                     # A2 corta la entrada normal del mando
    r[3] = counter & 0xFF
    r[4] = (counter >> 8) & 0xFF
    r[5] = target
    off = 6
    for f in frames:
        r[off:off + len(f)] = f
        off += len(f)
    return _crc(r)


# ------------------------------------------------------------------ SBC (libsbc por ctypes)
class _SbcT(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_ulong), ("frequency", ctypes.c_uint8),
                ("blocks", ctypes.c_uint8), ("subbands", ctypes.c_uint8),
                ("mode", ctypes.c_uint8), ("allocation", ctypes.c_uint8),
                ("bitpool", ctypes.c_uint8), ("endian", ctypes.c_uint8),
                ("priv", ctypes.c_void_p), ("priv_alloc_base", ctypes.c_void_p)]


class _SbcBig(_SbcT):
    _fields_ = [("reserve", ctypes.c_uint8 * 256)]   # margen por si la libreria es mas nueva


class SbcEncoder:
    def __init__(self, prof, rate=32000, alloc=None):
        path = ctypes.util.find_library("sbc") or "libsbc.so.1"
        lib = ctypes.CDLL(path)
        lib.sbc_init.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.sbc_encode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t,
                                   ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.POINTER(ctypes.c_ssize_t)]
        lib.sbc_encode.restype = ctypes.c_ssize_t
        lib.sbc_get_frame_length.argtypes = [ctypes.c_void_p]
        lib.sbc_get_frame_length.restype = ctypes.c_size_t
        lib.sbc_get_codesize.argtypes = [ctypes.c_void_p]
        lib.sbc_get_codesize.restype = ctypes.c_size_t
        lib.sbc_finish.argtypes = [ctypes.c_void_p]
        self.lib, self.sbc = lib, _SbcBig()
        ptr = ctypes.byref(self.sbc)
        if lib.sbc_init(ptr, 0) != 0:
            raise RuntimeError("sbc_init fallo")
        s = self.sbc
        s.frequency = 0x01 if rate == 32000 else 0x00                 # 32 kHz o 16 kHz
        s.blocks, s.subbands = 0x03, 0x01                             # 16 bloques, 8 subbandas
        s.mode = prof["mode"]
        s.allocation = prof["alloc"] if alloc is None else alloc
        s.bitpool, s.endian = prof["bitpool"], 0
        flen = lib.sbc_get_frame_length(ptr)
        csize = lib.sbc_get_codesize(ptr)
        if flen != prof["frame_len"] or csize != PCM_PER_FRAME:
            raise RuntimeError(f"libsbc dio frame={flen} codesize={csize}; "
                               f"se esperaba {prof['frame_len']} y {PCM_PER_FRAME}")
        self.flen = flen

    def encode(self, pcm):
        out = ctypes.create_string_buffer(self.flen + 16)
        written = ctypes.c_ssize_t(0)
        used = self.lib.sbc_encode(ctypes.byref(self.sbc), bytes(pcm), PCM_PER_FRAME,
                                   out, len(out), ctypes.byref(written))
        if used < 0 or written.value != self.flen:
            raise RuntimeError("sbc_encode devolvio un frame inesperado")
        return out.raw[:self.flen]

    def close(self):
        self.lib.sbc_finish(ctypes.byref(self.sbc))


# ------------------------------------------------------------------ transmision
class Streamer:
    def __init__(self, dev, mac, enc, target, volume, rgb, rate):
        self.fd = os.open(dev, os.O_RDWR)
        self.rate, self.fpr = rate, frames_per_report(rate)
        self.interval = self.fpr * SAMPLES_PER_FRAME / rate
        self.mac, self.enc, self.target = mac, enc, TARGETS[target]
        self.rgb = rgb
        self.sv = volume if target == "speaker" else 0
        self.jv = volume
        self.counter = 0
        self.last_ctl = 0.0
        self.last_sniff = 0.0

    def _w(self, data):
        os.write(self.fd, data)

    def arm(self):
        self._w(control_report(self.sv, self.jv, self.rgb))
        self.last_ctl = time.monotonic()

    def disarm(self):
        try:
            self._w(control_report(0, 0, self.rgb, armed=False))
        except OSError:
            pass

    def sniff_off(self):
        if self.mac and shutil.which("hcitool"):
            subprocess.run(["hcitool", "lp", self.mac, "RSWITCH"], capture_output=True)
        self.last_sniff = time.monotonic()

    def send(self, pcm):
        frames = [self.enc.encode(pcm[i * PCM_PER_FRAME:(i + 1) * PCM_PER_FRAME])
                  for i in range(self.fpr)]
        self._w(audio_report(self.counter, frames, self.target))
        self.counter = (self.counter + self.fpr) & 0xFFFF
        now = time.monotonic()
        if now - self.last_ctl > 1.0:        # la luz se apaga con audio: reenviarla
            self.arm()
        if now - self.last_sniff > 30:
            self.sniff_off()

    def play(self, source, stop):
        """source() devuelve fpr*512 bytes de PCM s16le estereo (o None = silencio)."""
        silence = bytes(self.fpr * PCM_PER_FRAME)
        self.sniff_off()
        self.arm()
        for _ in range(max(1, PRIME_FRAMES // self.fpr)):   # arranque con adelanto
            self.send(source() or silence)
        nxt = time.monotonic()
        while not stop():
            nxt += self.interval
            delay = nxt - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.send(source() or silence)

    def close(self):
        self.disarm()
        os.close(self.fd)


# ------------------------------------------------------------------ fuentes de audio
def tone_source(seconds, rate, freq=1000, amp=0.3):
    fpr = frames_per_report(rate)
    total = int(seconds * rate / (fpr * SAMPLES_PER_FRAME))
    state = {"i": 0, "n": 0}

    def src():
        if state["n"] >= total:
            return None
        buf = bytearray()
        for _ in range(fpr * SAMPLES_PER_FRAME):
            v = int(32767 * amp * math.sin(2 * math.pi * freq * state["i"] / rate))
            buf += struct.pack("<hh", v, v)
            state["i"] += 1
        state["n"] += 1
        return bytes(buf)

    return src, lambda: state["n"] >= total


class SinkCapture:
    def __init__(self, rate):
        self.rate, self.fpr = rate, frames_per_report(rate)
        self.modules, self.proc, self.buf = [], None, bytearray()
        self.lock, self.run = threading.Lock(), True

    def start(self):
        out = subprocess.run(
            ["pactl", "load-module", "module-null-sink", f"sink_name={SINK}", f"rate={self.rate}",
             "channels=2", 'sink_properties=device.description="DS4 Speaker (Bluetooth)"'],
            capture_output=True, text=True)
        if out.returncode == 0:
            self.modules.append(out.stdout.strip())
        self.proc = subprocess.Popen(
            ["parec", "-d", f"{SINK}.monitor", "--format=s16le", f"--rate={self.rate}",
             "--channels=2", "--latency-msec=16"], stdout=subprocess.PIPE)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while self.run:
            d = self.proc.stdout.read(512)
            if not d:
                break
            with self.lock:
                self.buf += d
                if len(self.buf) > self.rate * 4 // 2:     # tope ~0,5 s: descarta lo viejo
                    del self.buf[:len(self.buf) - self.rate * 4 // 4]

    def chunk(self):
        n = self.fpr * PCM_PER_FRAME
        with self.lock:
            if len(self.buf) < n:
                return None
            d = bytes(self.buf[:n])
            del self.buf[:n]
        return d

    def stop(self):
        self.run = False
        if self.proc:
            self.proc.terminate()
        for m in reversed(self.modules):
            subprocess.run(["pactl", "unload-module", m], capture_output=True)


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["tone", "run", "check"])
    ap.add_argument("--profile", choices=list(PROFILES), default="joint48")
    ap.add_argument("--rate", type=int, choices=[32000, 16000], default=32000,
                    help="frecuencia SBC; las fuentes difieren: probar ambas")
    ap.add_argument("--alloc", choices=["loudness", "snr"], help="sobrescribe el metodo de asignacion SBC")
    ap.add_argument("--target", choices=list(TARGETS), default="speaker")
    ap.add_argument("--volume", type=int, default=40, help="0..79 (79 = maximo del mando)")
    ap.add_argument("--seconds", type=float, default=3)
    ap.add_argument("--light", default="0,0,64", help="R,G,B de la barra de luz")
    a = ap.parse_args()

    dev, mac = find_pad()
    if not dev:
        print("No encuentro un DS4 por Bluetooth (conectalo sin cable y repite).")
        return 1
    rgb = tuple(max(0, min(255, int(x))) for x in a.light.split(","))
    prof = PROFILES[a.profile]
    alloc = None if not a.alloc else (1 if a.alloc == "snr" else 0)
    try:
        enc = SbcEncoder(prof, a.rate, alloc)
    except Exception as e:   # noqa
        print("Problema con libsbc:", e)
        return 1
    print(f"Mando {dev} {mac or ''}  perfil {a.profile}  {a.rate} Hz  destino {a.target}  volumen {a.volume}")
    if a.cmd == "check":
        print("Todo listo: libsbc y el mando se ven bien.")
        return 0
    if not os.access(dev, os.W_OK):
        print(f"Sin permiso. Ejecuta:  sudo setfacl -m u:$USER:rw {dev}")
        return 1

    st = Streamer(dev, mac, enc, a.target, max(0, min(79, a.volume)), rgb, a.rate)
    stopped = {"v": False}
    signal.signal(signal.SIGTERM, lambda *_: stopped.update(v=True))
    signal.signal(signal.SIGINT, lambda *_: stopped.update(v=True))
    cap = None
    try:
        if a.cmd == "tone":
            src, done = tone_source(a.seconds, a.rate)
            st.play(src, lambda: stopped["v"] or done())
        else:
            cap = SinkCapture(a.rate)
            cap.start()
            print(f'Elige la salida "DS4 Speaker (Bluetooth)" en el mezclador. Detener: pkill -f bt_speaker')
            st.play(cap.chunk, lambda: stopped["v"])
    except OSError as e:
        print("Error de escritura al mando:", e)
    finally:
        if cap:
            cap.stop()
        st.close()
        enc.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
