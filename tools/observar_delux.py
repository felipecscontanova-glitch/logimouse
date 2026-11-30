#!/usr/bin/env python3
"""Observador do receptor DELUX M900 Pro 8K (1d57:fa65) para descobrir o protocolo.

Fica rodando em segundo plano enquanto o receptor estiver conectado e grava, com hora:
- os relatórios da interface de configuração, só quando algum valor muda (o receptor
  repete o mesmo relatório a cada ~2 s enquanto o mouse está ativo);
- quando o mouse acorda e quando entra em repouso;
- quanto o mouse foi usado em cada período (só a contagem de eventos, nunca a posição);
- um "ainda igual" a cada 10 min de uso, para ver o valor ao longo do tempo.

Só LÊ. Nunca envia nada ao mouse ou ao receptor e não abre as interfaces de teclado.

Uso:
  observar_delux.py              roda o observador (o serviço chama assim)
  observar_delux.py --resumo     mostra a linha do tempo dos valores gravados
  observar_delux.py --instalar   instala e liga como serviço do usuário (systemd)
  observar_delux.py --remover    desliga e remove o serviço (o log fica)
"""
import glob
import os
import select
import shutil
import subprocess
import sys
import time

VID_PID = "00001D57:0000FA65"
STATE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "logimouse")
LOG = os.path.join(STATE, "delux-observacao.log")
MAX_LOG = 5 * 1024 * 1024
IDLE = 10.0          # segundos sem relatório = mouse em repouso
HEARTBEAT = 600.0    # "ainda igual" a cada 10 min de uso
SERVICE = "logimouse-observador-delux.service"
INSTALL_DIR = os.path.expanduser("~/.local/share/logimouse-observador")
UNIT_DIR = os.path.expanduser("~/.config/systemd/user")


def ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Log:
    def __init__(self, path=LOG):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.fh = open(path, "a", buffering=1)

    def write(self, text):
        if self.fh.tell() > MAX_LOG:
            self.fh.close()
            os.replace(self.path, self.path + ".1")
            self.fh = open(self.path, "a", buffering=1)
        self.fh.write(f"{ts()}  {text}\n")


def find_nodes(root="/sys/class/hidraw"):
    """{'config': /dev/hidrawN, 'mouse': /dev/hidrawM} do receptor, se estiver conectado."""
    found = {}
    for h in sorted(glob.glob(os.path.join(root, "hidraw*"))):
        try:
            with open(os.path.join(h, "device", "uevent")) as fh:
                if VID_PID not in fh.read().upper():
                    continue
            with open(os.path.join(h, "device", "report_descriptor"), "rb") as fh:
                desc = fh.read()
        except OSError:
            continue
        dev = "/dev/" + os.path.basename(h)
        if b"\x06\x00\xff" in desc:                      # página do fabricante (0xFF00)
            found["config"] = dev
        elif desc.startswith(b"\x05\x01\x09\x02\xa1\x01"):  # coleção Mouse
            found["mouse"] = dev
    return found


def describe(report):
    """Texto legível para um relatório; o ID 3 traz o modelo e o provável nível de bateria."""
    hexs = report.hex(" ")
    if len(report) >= 5 and report[0] == 0x03:
        return f"{hexs}   (modelo 0x{report[1]:02x}, b2=0x{report[2]:02x}, b3={report[3]}, b4={report[4]})"
    return hexs


def observe(log, clock=time.monotonic, nodes_fn=find_nodes, stop=lambda: False):
    fds = {}
    last = {}            # id do relatório -> bytes
    awake = False
    last_report = 0.0
    last_beat = 0.0
    session_start = 0.0
    moves = 0
    connected = False
    log.write("observador iniciado (só leitura)")
    while not stop():
        if not fds:
            nodes = nodes_fn()
            if "config" not in nodes:
                if connected:
                    log.write("receptor desconectado")
                    connected = False
                time.sleep(3)
                continue
            for kind, path in nodes.items():
                try:
                    fds[os.open(path, os.O_RDONLY | os.O_NONBLOCK)] = kind
                except OSError as e:
                    log.write(f"sem acesso a {path} ({kind}): {e.strerror}")
            if not any(k == "config" for k in fds.values()):
                for fd in fds:
                    os.close(fd)
                fds = {}
                time.sleep(30)
                continue
            connected = True
            log.write("receptor conectado: " + ", ".join(f"{k}={p}" for k, p in sorted(nodes.items())))
        ready, _, _ = select.select(list(fds), [], [], 1.0)
        now = clock()
        for fd in ready:
            kind = fds[fd]
            try:
                data = os.read(fd, 128)
            except OSError:
                data = b""
            if not data:
                for f in fds:
                    os.close(f)
                fds = {}
                log.write("receptor desconectado")
                connected = False
                awake = False
                break
            if kind == "mouse":
                moves += 1
                continue
            if data[0] == 0x02:  # tecla de mídia
                continue
            if not awake:
                awake = True
                session_start = now
                moves = 0
                last_beat = now
                log.write("mouse acordou")
            last_report = now
            rid = data[0]
            if last.get(rid) != data:
                old = last.get(rid)
                last[rid] = data
                log.write(("MUDOU   " if old else "valor   ") + describe(data))
                last_beat = now
            elif now - last_beat >= HEARTBEAT:
                log.write("igual   " + describe(data))
                last_beat = now
        if awake and fds and now - last_report > IDLE:
            awake = False
            mins = (last_report - session_start) / 60
            log.write(f"mouse em repouso (ativo por {mins:.1f} min, {moves} eventos de movimento/clique)")
    for fd in fds:
        os.close(fd)


def summary(path=LOG, out=print):
    lines = []
    for p in (path + ".1", path):
        if os.path.exists(p):
            with open(p) as fh:
                lines += fh.read().splitlines()
    if not lines:
        out(f"Nada gravado ainda em {path}")
        return
    keep = ("valor", "MUDOU", "igual", "acordou", "repouso", "conectado", "desconectado", "sem acesso")
    for line in lines:
        if any(k in line for k in keep):
            out(line)


def install():
    os.makedirs(INSTALL_DIR, exist_ok=True)
    os.makedirs(UNIT_DIR, exist_ok=True)
    target = os.path.join(INSTALL_DIR, "observar_delux.py")
    shutil.copy2(os.path.abspath(__file__), target)
    with open(os.path.join(UNIT_DIR, SERVICE), "w") as fh:
        fh.write(f"""[Unit]
Description=LogiMouse: observador do receptor DELUX M900 Pro 8K (só leitura)

[Service]
ExecStart={sys.executable} -I {target}
Restart=always
RestartSec=10
Nice=10

[Install]
WantedBy=default.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", SERVICE], check=True)
    print(f"Observador ligado. Log: {LOG}")


def remove():
    subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE], check=False)
    for p in (os.path.join(UNIT_DIR, SERVICE), os.path.join(INSTALL_DIR, "observar_delux.py")):
        if os.path.exists(p):
            os.remove(p)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"Observador removido. O log continua em {LOG}")


def main(argv):
    if "--resumo" in argv:
        summary()
    elif "--instalar" in argv:
        install()
    elif "--remover" in argv:
        remove()
    else:
        observe(Log())


if __name__ == "__main__":
    main(sys.argv[1:])
