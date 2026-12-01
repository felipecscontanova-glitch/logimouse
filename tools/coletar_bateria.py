#!/usr/bin/env python3
"""Coletor de bateria, volume e ajustes do LogiMouse, para entender os saltos de bateria.

Roda em segundo plano e, a cada minuto, lê:
- a bateria que cada aparelho informa direto (G305 e outros Logitech pelo HID++,
  headset MCHOSE pelo relatório 0x55), com tensão e estado de carga quando houver;
- o que o sistema mostra para os mesmos aparelhos (UPower e driver do kernel);
- por onde o headset está ligado (cabo USB ou receptor) e se está tocando áudio;
- o volume e o mudo da saída e do microfone padrão, e qual saída está em uso;
- os ajustes salvos pelo LogiMouse (config.json): DPI, luzes, equalizador etc.

Grava só o que MUDOU, uma linha JSON por mudança, mais uma foto completa a cada 30 min.
Só faz as mesmas perguntas de bateria que o LogiMouse já faz; não muda nenhum ajuste.

Uso:
  coletar_bateria.py              roda o coletor (o serviço chama assim)
  coletar_bateria.py --uma-vez    lê tudo uma vez e mostra na tela, sem gravar
  coletar_bateria.py --resumo     linha do tempo legível do que foi gravado
  coletar_bateria.py --instalar   instala e liga como serviço do usuário (systemd)
  coletar_bateria.py --remover    desliga e remove o serviço (o log fica)
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time


def _add_package_path():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "..", "src"), os.path.expanduser("~/.local/share/logimouse")):
        if os.path.exists(os.path.join(p, "logimouse", "hidpp.py")):
            sys.path.insert(0, os.path.abspath(p))
            return


_add_package_path()

STATE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "logimouse")
LOG = os.path.join(STATE, "coleta.jsonl")
MAX_LOG = 10 * 1024 * 1024
POLL = 60.0
SNAPSHOT = 1800.0
REDISCOVER = 300.0
CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                      "logimouse", "config.json")
CONFIG_SKIP = ("last_update_check", "sync_seen")   # mudam sozinhos, só fariam barulho
SERVICE = "logimouse-coletor.service"
INSTALL_DIR = os.path.expanduser("~/.local/share/logimouse-observador")
UNIT_DIR = os.path.expanduser("~/.config/systemd/user")
SW_ID = 0x0C   # o painel e a bandeja usam 0x0B: assim um não pega a resposta do outro


def _run(cmd, timeout=5):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


# --------------------------------------------------------------------------
# Leituras (cada uma devolve um dict plano: chave -> valor simples)
# --------------------------------------------------------------------------
def battery_fields(prefix, b):
    out = {f"{prefix}.pct": b.get("percent")}
    for k, name in (("level", "nivel"), ("status", "estado"), ("voltage", "mV")):
        if b.get(k) is not None:
            out[f"{prefix}.{name}"] = b[k]
    return out


def flatten(obj, prefix=""):
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(flatten(v, f"{prefix}/{k}"))
    else:
        out[prefix] = json.dumps(obj, ensure_ascii=False) if isinstance(obj, list) else obj
    return out


def read_config(path=CONFIG):
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {"ajuste" + k: v for k, v in flatten(data).items()
            if k.strip("/").split("/")[0] not in CONFIG_SKIP}


def parse_wpctl_volume(text):
    """'Volume: 0.40 [MUTED]' -> (40, True)."""
    m = re.search(r"Volume:\s*([\d.]+)", text or "")
    if not m:
        return None, None
    return round(float(m.group(1)) * 100), "MUTED" in text


def read_audio(run=_run):
    out = {}
    for key, target in (("saida", "@DEFAULT_AUDIO_SINK@"), ("microfone", "@DEFAULT_AUDIO_SOURCE@")):
        vol, muted = parse_wpctl_volume(run(["wpctl", "get-volume", target]))
        if vol is None:
            continue
        out[f"audio.{key}.volume"] = vol
        out[f"audio.{key}.mudo"] = muted
        m = re.search(r'node\.description\s*=\s*"([^"]*)"', run(["wpctl", "inspect", target]))
        if m:
            out[f"audio.{key}.nome"] = m.group(1)
    return out


def read_alsa(root="/proc/asound"):
    """Para cada placa USB com 'headset' no nome: está tocando? gravando?"""
    out = {}
    for card in glob.glob(os.path.join(root, "card[0-9]*")):
        try:
            with open(os.path.join(card, "id")) as fh:
                cid = fh.read().strip()
        except OSError:
            continue
        if "headset" not in cid.lower():
            continue
        for kind, suffix in (("tocando", "p"), ("gravando", "c")):
            running = False
            for st in glob.glob(os.path.join(card, f"pcm*{suffix}", "sub*", "status")):
                try:
                    with open(st) as fh:
                        running = running or "RUNNING" in fh.read()
                except OSError:
                    pass
            out[f"som.{cid}.{kind}"] = running
    return out


def read_kernel(root="/sys/class/power_supply"):
    """Bateria que o driver do kernel publica para mouses/fones (o que o sistema usa)."""
    out = {}
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        def rd(f, d=d):
            try:
                with open(os.path.join(d, f)) as fh:
                    return fh.read().strip()
            except OSError:
                return None
        if rd("scope") != "Device":
            continue
        name = rd("model_name") or os.path.basename(d)
        for f in ("capacity", "capacity_level", "status", "voltage_now"):
            v = rd(f)
            if v is not None:
                out[f"kernel.{name}.{f}"] = int(v) if v.isdigit() else v
    return out


def read_upower(run=_run):
    """O número que o GNOME mostra (inclui os 'chutes' 0%/55% do UPower)."""
    from logimouse.headset import parse_upower_info
    out = {}
    for path in run(["upower", "-e"]).split():
        if "DisplayDevice" in path:
            continue
        info = parse_upower_info(run(["upower", "-i", path]))
        if info.get("power-supply") == "yes":
            continue
        name = (info.get("model") or os.path.basename(path)).strip()
        m = re.match(r"(\d+)", info.get("percentage", ""))
        out[f"sistema.{name}.pct"] = int(m.group(1)) if m else None
        out[f"sistema.{name}.estado"] = info.get("state")
        if info.get("battery-level"):
            out[f"sistema.{name}.nivel"] = info["battery-level"]
    return out


def usb_present(vid_pid, root="/sys/bus/usb/devices"):
    vid, pid = vid_pid
    for d in glob.glob(os.path.join(root, "*")):
        try:
            with open(os.path.join(d, "idVendor")) as a, open(os.path.join(d, "idProduct")) as b:
                if int(a.read(), 16) == vid and int(b.read(), 16) == pid:
                    return True
        except (OSError, ValueError):
            continue
    return False


# --------------------------------------------------------------------------
# Aparelhos lidos diretamente (mantidos abertos entre as leituras)
# --------------------------------------------------------------------------
class Devices:
    def __init__(self):
        self.logi, self.heads = [], []
        self.found_at = -REDISCOVER

    def close(self):
        for d in self.logi:
            try:
                d.t.close()
            except Exception:
                pass
        for h in self.heads:
            try:
                h.close()
            except Exception:
                pass
        self.logi, self.heads = [], []

    def discover(self, now):
        from logimouse import hidpp, headset
        self.close()
        self.found_at = now
        try:
            self.logi, _ = hidpp.discover()
        except Exception:
            self.logi = []
        for d in self.logi:
            d.sw_id = SW_ID
        try:
            self.heads, _ = headset.discover_mchose()
        except Exception:
            self.heads = []

    def read(self, now):
        if now - self.found_at >= REDISCOVER or not (self.logi or self.heads):
            self.discover(now)
        out, broken = {}, False
        for d in self.logi:
            key = f"aparelho.{d.name}"
            try:
                out.update(battery_fields(key, d.battery()))
            except OSError:
                out[f"{key}.pct"] = "receptor saiu"
                broken = True
            except Exception as e:  # mouse dormindo/desligado: o receptor não tem resposta
                out[f"{key}.pct"] = "sem resposta"
                out[f"{key}.motivo"] = type(e).__name__
        for h in self.heads:
            key = f"aparelho.{h.name}"
            out[f"{key}.ligacao"] = h.connection
            try:
                out.update(battery_fields(key, h.battery()))
            except Exception as e:
                out[f"{key}.pct"] = "sem resposta"
                out[f"{key}.motivo"] = str(e)[:80]
                broken = broken or "USB" in str(e)
        if broken:
            self.found_at = -REDISCOVER
        return out


def read_links():
    from logimouse import headset
    out = {}
    for vp, label in ((k, v) for k, v in headset.KNOWN_MODELS.items()):
        kind = "cabo" if vp in headset.MCHOSE_CABLE else "receptor"
        out[f"usb.{label}.{kind}"] = usb_present(vp)
    return out


def sample(devices, now):
    s = {}
    for fn in (lambda: devices.read(now), read_links, read_kernel, read_upower, read_audio, read_alsa,
               read_config):
        try:
            s.update(fn())
        except Exception as e:
            s[f"erro.{getattr(fn, '__name__', 'leitura')}"] = str(e)[:120]
    return s


# --------------------------------------------------------------------------
# Gravação
# --------------------------------------------------------------------------
def changes(old, new):
    """[(chave, antes, depois)] do que mudou, apareceu ou sumiu."""
    out = []
    for k in sorted(set(old) | set(new)):
        if old.get(k, "∅") != new.get(k, "∅"):
            out.append((k, old.get(k), new.get(k)))
    return out


class Log:
    def __init__(self, path=LOG):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.fh = open(path, "a", buffering=1)

    def write(self, **rec):
        if self.fh.tell() > MAX_LOG:
            self.fh.close()
            os.replace(self.path, self.path + ".1")
            self.fh = open(self.path, "a", buffering=1)
        rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), **rec}
        self.fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def collect(log, sampler, clock=time.monotonic, sleep=time.sleep, stop=lambda: False, poll=POLL):
    last, last_snap = {}, None
    log.write(ev="inicio")
    while not stop():
        now = clock()
        cur = sampler(now)
        if last_snap is None or now - last_snap >= SNAPSHOT:
            log.write(ev="foto", dados=cur)
            last_snap = now
        else:
            for k, a, b in changes(last, cur):
                log.write(ev="mudou", k=k, antes=a, depois=b)
        last = cur
        sleep(poll)


# --------------------------------------------------------------------------
# Resumo legível
# --------------------------------------------------------------------------
def read_records(path=LOG):
    recs = []
    for p in (path + ".1", path):
        if os.path.exists(p):
            with open(p) as fh:
                for line in fh:
                    try:
                        recs.append(json.loads(line))
                    except ValueError:
                        pass
    return recs


def summary(path=LOG, out=print, only=None):
    recs = read_records(path)
    if not recs:
        out(f"Nada gravado ainda em {path}")
        return
    for r in recs:
        if r["ev"] == "inicio":
            out(f"{r['t']}  ---- coletor iniciado")
        elif r["ev"] == "foto":
            items = {k: v for k, v in r["dados"].items() if not only or only.lower() in k.lower()}
            if not only:
                items = {k: v for k, v in items.items() if not k.startswith("ajuste/")}
            out(f"{r['t']}  foto: " + ", ".join(f"{k}={v}" for k, v in items.items()))
        elif r["ev"] == "mudou" and (not only or only.lower() in r["k"].lower()):
            out(f"{r['t']}  {r['k']}: {r['antes']} -> {r['depois']}")


# --------------------------------------------------------------------------
# Serviço
# --------------------------------------------------------------------------
def install():
    os.makedirs(INSTALL_DIR, exist_ok=True)
    os.makedirs(UNIT_DIR, exist_ok=True)
    target = os.path.join(INSTALL_DIR, "coletar_bateria.py")
    shutil.copy2(os.path.abspath(__file__), target)
    with open(os.path.join(UNIT_DIR, SERVICE), "w") as fh:
        fh.write(f"""[Unit]
Description=LogiMouse: coletor de bateria, volume e ajustes (só leitura)
After=pipewire.service

[Service]
ExecStart={sys.executable} -I {target}
Restart=always
RestartSec=30
Nice=10

[Install]
WantedBy=default.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", SERVICE], check=True)
    print(f"Coletor ligado. Log: {LOG}")


def remove():
    subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE], check=False)
    for p in (os.path.join(UNIT_DIR, SERVICE), os.path.join(INSTALL_DIR, "coletar_bateria.py")):
        if os.path.exists(p):
            os.remove(p)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"Coletor removido. O log continua em {LOG}")


def main(argv):
    if "--resumo" in argv:
        rest = [a for a in argv if not a.startswith("--")]
        summary(only=rest[0] if rest else None)
    elif "--uma-vez" in argv:
        devs = Devices()
        for k, v in sample(devs, time.monotonic()).items():
            print(f"{k} = {v}")
        devs.close()
    elif "--instalar" in argv:
        install()
    elif "--remover" in argv:
        remove()
    else:
        devs = Devices()
        try:
            collect(Log(), lambda now: sample(devs, now))
        finally:
            devs.close()


if __name__ == "__main__":
    main(sys.argv[1:])
