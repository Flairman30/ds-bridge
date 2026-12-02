import asyncio
import fcntl
import glob
import hashlib
import io
import json
import os
import pwd
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import urllib.request
import zipfile

import decky

RULES_DST = "/etc/udev/rules.d/99-ds-bridge.rules"
PY = "/usr/bin/python3"
SONY = 0x054C
REPO = "Flairman30/ds-bridge"
ASSET = "DS-Bridge-decky.zip"
DEFAULTS = {"auto": True, "selected": "", "enabled": [], "manual": [],
            "audio_mode": "off", "prev_sink": ""}


def _clean_env():
    # Decky va empaquetado: su LD_LIBRARY_PATH puede romper binarios del sistema.
    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONHOME", "PYTHONPATH"):
        env.pop(k, None)
    return env


def _ssl_context():
    # El Python de Decky va empaquetado y no encuentra los certificados del sistema.
    for p in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem",
              "/etc/pki/tls/certs/ca-bundle.crt"):
        if os.path.exists(p):
            return ssl.create_default_context(cafile=p)
    return ssl.create_default_context()


def _http(url, limit=30 * 1024 * 1024):
    if not url.startswith("https://"):
        raise ValueError("solo se permite HTTPS")
    req = urllib.request.Request(url, headers={"User-Agent": "ds-bridge-decky",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=25, context=_ssl_context()) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("archivo demasiado grande")
    return data


def _ver(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def _hid_nodes():
    for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            txt = open(h + "/device/uevent").read()
            m = re.search(r"HID_ID=([0-9A-Fa-f]+):([0-9A-Fa-f]+):([0-9A-Fa-f]+)", txt)
            bus, vid, pid = (int(x, 16) for x in m.groups())
        except Exception:
            continue
        yield "/dev/" + os.path.basename(h), bus, vid, pid


class Plugin:
    proc = None
    audio_proc = None
    update_info = None
    audio_msg = ""

    # ---- utilidades
    def _user(self):
        pw = pwd.getpwnam(decky.DECKY_USER)
        return pw.pw_name, pw.pw_uid, pw.pw_dir

    def _script(self):
        return os.path.join(decky.DECKY_PLUGIN_DIR, "defaults", "ds_bridge.py")

    def _as_user(self, *args):
        name, uid, home = self._user()
        return ["runuser", "-u", name, "--", "env", f"HOME={home}",
                f"XDG_RUNTIME_DIR=/run/user/{uid}", PY, self._script(), *args]

    def _settings_path(self):
        return os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")

    def _settings(self):
        try:
            data = json.load(open(self._settings_path()))
        except Exception:
            data = {}
        return {**DEFAULTS, **data}

    def _save(self, s):
        os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
        json.dump(s, open(self._settings_path(), "w"))

    def _catalog(self):
        try:
            base = json.load(open(os.path.join(decky.DECKY_PLUGIN_DIR, "defaults", "games.json")))
        except Exception:
            base = []
        s = self._settings()
        items = [{"name": g["name"], "note": g.get("note", ""), "manual": False} for g in base]
        items += [{"name": n, "note": "Agregado a mano", "manual": True} for n in s["manual"]]
        for it in items:
            it["enabled"] = it["name"] in s["enabled"]
        return items

    # ---- ciclo de vida
    async def _unload(self):
        await self._bt_stop()
        await self._stop_all()

    def _running(self):
        return self.proc is not None and self.proc.poll() is None

    async def _start(self):
        if self._running():
            return
        os.makedirs(decky.DECKY_PLUGIN_LOG_DIR, exist_ok=True)
        log = open(os.path.join(decky.DECKY_PLUGIN_LOG_DIR, "daemon.log"), "ab")
        self.proc = subprocess.Popen(self._as_user("run"), stdout=log, stderr=log, env=_clean_env())
        decky.logger.info("ds-bridge iniciado (pid %s)", self.proc.pid)

    async def _hide_real(self):
        # Espera al mando virtual (USB) y le quita el acceso al hidraw real (Bluetooth):
        # el daemon ya lo tiene abierto, y el juego solo debe ver el virtual.
        for _ in range(20):
            nodes = list(_hid_nodes())
            if any(b == 3 and v == SONY for _n, b, v, _p in nodes):
                for dev, bus, vid, _pid in nodes:
                    if bus == 5 and vid == SONY:
                        subprocess.run(["setfacl", "-b", dev], env=_clean_env())
                return
            await asyncio.sleep(0.5)

    def _restore_real(self):
        # Reaplica las reglas udev (uaccess) para devolverle el mando real a Steam.
        subprocess.run(["udevadm", "trigger", "--subsystem-match=hidraw", "--action=change"],
                       env=_clean_env())

    async def _stop_all(self):
        if self._running():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        self._restore_real()

    # ---- API para el frontend
    async def get_state(self):
        _n, uid, home = self._user()
        pads = []
        try:
            sk = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sk.settimeout(1)
            sk.connect(f"/run/user/{uid}/ds-bridge.sock")
            sk.sendall(json.dumps({"cmd": "status"}).encode())
            pads = json.loads(sk.recv(65536).decode()).get("pads", [])
            sk.close()
        except Exception:
            pass
        s = self._settings()
        games = self._catalog()
        if not s["selected"] and games:
            s["selected"] = games[0]["name"]
        conf = os.path.join(home, ".config", "ds-bridge")
        return {
            "running": self._running(), "pads": pads, "auto": s["auto"],
            "selected": s["selected"], "games": games,
            "perms": os.path.exists(RULES_DST),
            "descriptor": os.path.exists(os.path.join(conf, "ds4.rd")),
            "version": self._version(),
        }

    async def set_auto(self, value: bool):
        s = self._settings(); s["auto"] = bool(value); self._save(s)
        return True

    async def select_game(self, name: str):
        s = self._settings(); s["selected"] = name; self._save(s)
        return True

    async def set_game_enabled(self, name: str, enabled: bool):
        s = self._settings()
        en = [n for n in s["enabled"] if n != name]
        if enabled:
            en.append(name)
        s["enabled"] = en; self._save(s)
        return True

    async def add_manual(self, name: str):
        name = name.strip()
        if not name:
            return False
        s = self._settings()
        if name not in s["manual"]:
            s["manual"].append(name)
        if name not in s["enabled"]:
            s["enabled"].append(name)
        s["selected"] = name
        self._save(s)
        return True

    async def game_event(self, name: str, running: bool):
        s = self._settings()
        low = (name or "").lower().strip()
        if not s["auto"] or not low:
            return False
        if not any(e and (e.lower() in low or low in e.lower()) for e in s["enabled"]):
            return False
        if running:
            await self._start()
            await self._hide_real()
        else:
            await self._stop_all()
        return True

    async def set_running(self, value: bool):
        if value:
            await self._start()
            await self._hide_real()
        else:
            await self._stop_all()
        return True

    # ---- audio del mando (todo el sonido de la Deck al altavoz o al jack del DS4)
    def _user_cmd(self, *cmd):
        name, uid, home = self._user()
        return ["runuser", "-u", name, "--", "env", f"HOME={home}",
                f"XDG_RUNTIME_DIR=/run/user/{uid}", *cmd]

    def _pactl(self, *args):
        r = subprocess.run(self._user_cmd("pactl", *args), capture_output=True, text=True,
                           env=_clean_env())
        return r.stdout.strip() if r.returncode == 0 else ""

    def _sony_sink(self):
        for line in self._pactl("list", "short", "sinks").splitlines():
            parts = line.split("\t")
            if len(parts) > 1 and "Sony" in parts[1]:
                return parts[1]
        return ""

    def _find_pad(self, bus):
        # Mando real (no el virtual de UHID) por USB (bus 3) o Bluetooth (bus 5).
        for dev, b, vid, pid in _hid_nodes():
            if b == bus and vid == SONY and pid in (0x05C4, 0x09CC):
                # Por USB hay que descartar nuestro mando virtual (UHID). Por Bluetooth NO:
                # BlueZ tambien crea el mando real como UHID, y aparece bajo /virtual/.
                real = os.path.realpath("/sys/class/hidraw/" + os.path.basename(dev))
                if bus == 3 and "/virtual/" in real:
                    continue
                return dev
        return ""

    def _usb_route(self, route):
        # 3 = altavoz (canal derecho), 0 = jack. Hay que fijar antes el volumen del altavoz.
        dev = self._find_pad(3)
        if not dev:
            return False
        fd = os.open(dev, os.O_RDWR)
        try:
            if route == 3:
                r = bytearray(32)
                r[0], r[1], r[22], r[23] = 5, 0x80, 0x4F, 0x85
                os.write(fd, bytes(r))
            fcntl.ioctl(fd, 0xC0034806, bytes([0xE0, 0, route]))   # HIDIOCSFEATURE(3)
        finally:
            os.close(fd)
        return True

    def _bt_running(self):
        return self.audio_proc is not None and self.audio_proc.poll() is None

    async def _bt_stop(self):
        if self._bt_running():
            self.audio_proc.terminate()
            try:
                self.audio_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.audio_proc.kill()
        self.audio_proc = None

    async def audio_get(self):
        s = self._settings()
        sink = "ds4bt_speaker" if self._bt_running() else self._sony_sink()
        vol = None
        if sink:
            m = re.search(r"(\d+)%", self._pactl("get-sink-volume", sink))
            vol = int(m.group(1)) if m else None
        return {"mode": s["audio_mode"], "usb": bool(self._find_pad(3)),
                "bt": bool(self._find_pad(5)), "volume": vol, "msg": self.audio_msg}

    async def audio_set_mode(self, mode: str):
        s = self._settings()
        self.audio_msg = ""
        await self._bt_stop()
        if mode == "off":
            if self._find_pad(3):
                self._usb_route(0)
            if s["prev_sink"]:
                self._pactl("set-default-sink", s["prev_sink"])
            s["audio_mode"] = "off"
            self._save(s)
            return True
        prev = self._pactl("get-default-sink")
        if self._find_pad(3):                       # cable USB
            self._usb_route(3 if mode == "speaker" else 0)
            await asyncio.sleep(0.5)
            sink = self._sony_sink()
        elif self._find_pad(5):                     # Bluetooth (experimental)
            if self._running():
                self.audio_msg = "Detén el bridge antes de usar el audio por Bluetooth."
                return False
            dev = self._find_pad(5)
            subprocess.run(["setfacl", "-m", f"u:{self._user()[0]}:rw", dev], env=_clean_env())
            script = os.path.join(decky.DECKY_PLUGIN_DIR, "defaults", "bt_speaker.py")
            os.makedirs(decky.DECKY_PLUGIN_LOG_DIR, exist_ok=True)
            log = open(os.path.join(decky.DECKY_PLUGIN_LOG_DIR, "bt_speaker.log"), "ab")
            self.audio_proc = subprocess.Popen(
                self._user_cmd(PY, script, "run", "--target", "speaker" if mode == "speaker" else "jack",
                               "--volume", "79"), stdout=log, stderr=log, env=_clean_env())
            sink = ""
            for _ in range(20):
                await asyncio.sleep(0.3)
                if "ds4bt_speaker" in self._pactl("list", "short", "sinks"):
                    sink = "ds4bt_speaker"
                    break
        else:
            self.audio_msg = "No hay un DualShock 4 conectado."
            return False
        if not sink:
            self.audio_msg = "No se encontró la salida de audio del mando."
            await self._bt_stop()
            return False
        if prev and prev != sink and "Sony" not in prev and prev != "ds4bt_speaker":
            s["prev_sink"] = prev
        s["audio_mode"] = mode
        self._save(s)
        self._pactl("set-default-sink", sink)
        return True

    async def audio_set_volume(self, percent: int):
        sink = "ds4bt_speaker" if self._bt_running() else self._sony_sink()
        if not sink:
            return False
        self._pactl("set-sink-volume", sink, f"{max(0, min(100, int(percent)))}%")
        return True

    # ---- actualizaciones desde GitHub Releases
    def _version(self):
        try:
            return json.load(open(os.path.join(decky.DECKY_PLUGIN_DIR, "package.json")))["version"]
        except Exception:
            return "0.0.0"

    async def update_check(self):
        out = {"current": self._version(), "latest": "", "available": False, "notes": "", "error": ""}
        self.update_info = None
        loop = asyncio.get_running_loop()
        try:
            rel = json.loads(await loop.run_in_executor(
                None, _http, f"https://api.github.com/repos/{REPO}/releases/latest"))
            assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
            out["latest"] = rel.get("tag_name", "").lstrip("v")
            out["notes"] = (rel.get("body") or "")[:300]
            if ASSET not in assets or ASSET + ".sha256" not in assets:
                out["error"] = "La release no trae el paquete y su suma SHA-256."
            elif _ver(out["latest"]) > _ver(out["current"]):
                out["available"] = True
                self.update_info = {"zip": assets[ASSET], "sha": assets[ASSET + ".sha256"]}
        except Exception as e:
            out["error"] = f"No se pudo consultar GitHub: {e}"
        return out

    def _apply_zip(self, data):
        z = zipfile.ZipFile(io.BytesIO(data))
        top = "DS Bridge/"
        names = z.namelist()
        for n in names:
            if n.startswith("/") or ".." in n.split("/") or not n.startswith(top):
                raise ValueError("el paquete tiene rutas no validas")
        for need in ("plugin.json", "main.py", "package.json", "dist/index.js"):
            if top + need not in names:
                raise ValueError(f"falta {need} en el paquete")
        if json.loads(z.read(top + "plugin.json")).get("name") != "DS Bridge":
            raise ValueError("el paquete no es el plugin esperado")
        tmp = tempfile.mkdtemp(prefix="dsb-")
        z.extractall(tmp)
        src, dst = os.path.join(tmp, "DS Bridge"), decky.DECKY_PLUGIN_DIR
        backup = os.path.join(tmp, "backup")
        shutil.copytree(dst, backup)
        try:
            shutil.copytree(src, dst, dirs_exist_ok=True)
        except Exception:
            shutil.copytree(backup, dst, dirs_exist_ok=True)
            raise

    async def update_install(self):
        info = self.update_info
        if not info:
            return {"ok": False, "error": "Primero busca actualizaciones."}
        loop = asyncio.get_running_loop()
        try:
            data = await loop.run_in_executor(None, _http, info["zip"])
            want = (await loop.run_in_executor(None, _http, info["sha"])).decode().split()[0].lower()
            if hashlib.sha256(data).hexdigest() != want:
                raise ValueError("la suma SHA-256 no coincide")
            await self._bt_stop()
            await self._stop_all()
            self._apply_zip(data)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        subprocess.Popen(["sh", "-c", "sleep 2; systemctl restart plugin_loader"],
                         env=_clean_env(), start_new_session=True)
        return {"ok": True}

    async def install_perms(self):
        src = os.path.join(decky.DECKY_PLUGIN_DIR, "defaults", "99-ds-bridge.rules")
        shutil.copy(src, RULES_DST)
        with open("/etc/modules-load.d/ds-bridge.conf", "w") as f:
            f.write("uhid\n")
        env = _clean_env()
        for cmd in (["modprobe", "uhid"], ["udevadm", "control", "--reload-rules"],
                    ["udevadm", "trigger", "--subsystem-match=hidraw", "--subsystem-match=misc"]):
            subprocess.run(cmd, env=env)
        return True

    async def capture_descriptor(self):
        r = subprocess.run(self._as_user("capture-descriptor"), capture_output=True,
                           text=True, env=_clean_env())
        return (r.stdout + r.stderr).strip()
