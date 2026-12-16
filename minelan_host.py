#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MineLAN Host — publica automaticamente a sua partida LAN de Minecraft Java.

O que o programa faz, sozinho e em loop:
  1. Escuta os anúncios LAN do Minecraft e descobre quando uma partida abre/fecha.
  2. Consulta o servidor local (nome, versão, jogadores).
  3. Abre UM túnel TCP no Pinggy (via ssh) para a porta da partida.
  4. Publica a partida no site e envia um heartbeat a cada 60 s com dados novos.
  5. Vigia o túnel (a cada 10 s, testando de verdade a conexão) e o recria se cair.
  6. Quando a partida fecha: derruba o túnel e remove a partida do site.

Estados:
  WAITING_LAN      nenhuma partida aberta
  DETECTING        partida encontrada, consultando informações
  CREATING_TUNNEL  criando o túnel do Pinggy
  ONLINE           partida + túnel ok, heartbeat ativo
  RECONNECTING     túnel caiu/trocou de porta, criando outro
  STOPPING         partida fechou, limpando tudo

Requisitos: Python 3.8+ e o cliente OpenSSH (ssh) instalado. Só usa a biblioteca padrão.
Para gerar um .exe:  pyinstaller --onefile minelan_host.py
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional
from urllib.parse import urlsplit

# =============================================================================
# CONFIGURAÇÃO
# =============================================================================

API_URL = "https://partidasagora.onrender.com/partidas"

# Ciclos do sistema (segundos)
INTERVALO_LAN = 3            # descoberta/checagem da partida LAN
INTERVALO_TUNEL = 10         # verificação real do túnel
INTERVALO_HEARTBEAT = 60     # envio ao site
TICK = 1                     # "relógio" do laço principal

# Fechamento da LAN: o Minecraft anuncia a cada ~1,5 s. Só consideramos fechada
# depois de ficar sem anúncio por LAN_TIMEOUT s E o servidor não responder
# em CONFIRMACOES_FECHAMENTO checagens seguidas (evita falso negativo).
LAN_TIMEOUT = 8
CONFIRMACOES_FECHAMENTO = 2

# Reconexões: intervalo progressivo para não bombardear o Pinggy / o site.
BACKOFF = (2, 5, 10, 20, 30)
INTERVALO_SEM_INTERNET = 5   # sem internet: tenta a cada 5 s

# Túnel
FALHAS_PARA_REINICIAR = 2    # testes seguidos que falham antes de recriar o túnel
LIMITE_TUNEL_INACESSIVEL = 60  # túnel criado mas inacessível por tanto tempo => recria

# Timeouts de rede (segundos)
TIMEOUT_HTTP = 10
TIMEOUT_MC = 2
TIMEOUT_TESTE_TUNEL = 5

# Protocolo/limites de segurança
PROTOCOLO_MC = 767
MAX_PACOTE_MC = 1_048_576    # 1 MiB: ignora pacotes absurdos de um "servidor" malicioso
LIMITE_RESPOSTA_HTTP = 65_536

GRUPO_MULTICAST = "224.0.2.60"
PORTA_MULTICAST = 4445
PORTA_TRAVA = 47653          # garante uma única cópia do programa rodando

log = logging.getLogger("minelan")


# =============================================================================
# UTILITÁRIOS
# =============================================================================

def internet_ok() -> bool:
    """True se há internet (tenta falar com 2 servidores públicos)."""
    for host, porta in (("1.1.1.1", 443), ("8.8.8.8", 53)):
        try:
            with socket.create_connection((host, porta), timeout=3):
                return True
        except OSError:
            continue
    return False


def obter_ips_locais() -> set:
    """IPs que pertencem a este computador (para ignorar anúncios de outros PCs)."""
    ips = {"127.0.0.1"}
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(item[4][0])
    except OSError:
        pass
    try:  # IP da rota de saída (não envia nada de verdade)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as teste:
            teste.connect(("192.0.2.1", 80))
            ips.add(teste.getsockname()[0])
    except OSError:
        pass
    return ips


def limpar_texto(texto: str, limite: int) -> str:
    """Remove códigos de cor do Minecraft (§x) e caracteres de controle."""
    texto = re.sub(r"§.", "", texto)
    texto = "".join(c for c in texto if c.isprintable())
    return texto.strip()[:limite]


def separar_motd(motd: str):
    """O MOTD da LAN costuma ser '<jogador> - <mundo>'. Retorna (jogador, mundo)."""
    m = re.match(r"^(.+?) - (.+)$", motd)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return None, motd


def sanitizar_versao(versao) -> str:
    """Deixa a versão no formato que o site aceita (letras, números, . + -)."""
    texto = re.sub(r"[^0-9A-Za-z.+\-]", "", str(versao or "").replace(" ", "-"))[:20]
    return texto or "desconhecida"


def inteiro_seguro(valor, minimo: int, maximo: int, padrao: int) -> int:
    """Aceita só int de verdade (bool não vale) e força o intervalo."""
    if type(valor) is not int:
        return padrao
    return max(minimo, min(maximo, valor))


def separar_endereco(url: str):
    """'tcp://host:porta' -> (host, porta) ou None se o formato for estranho."""
    m = re.fullmatch(r"(?:tcp://)?([a-zA-Z0-9.-]+):(\d{1,5})", url or "")
    if not m or not 1 <= int(m.group(2)) <= 65535:
        return None
    return m.group(1), int(m.group(2))


# =============================================================================
# PROTOCOLO MINECRAFT (Server List Ping)
# =============================================================================

def criar_varint(valor: int) -> bytes:
    resultado = bytearray()
    while True:
        byte = valor & 0x7F
        valor >>= 7
        if valor:
            byte |= 0x80
        resultado.append(byte)
        if not valor:
            return bytes(resultado)


def ler_varint(dados: bytes, offset: int = 0):
    resultado = 0
    shift = 0
    while True:
        if offset >= len(dados):
            raise ValueError("VarInt incompleto")
        byte = dados[offset]
        offset += 1
        resultado |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return resultado, offset
        shift += 7
        if shift >= 35:
            raise ValueError("VarInt inválido")


def criar_pacote(payload: bytes) -> bytes:
    return criar_varint(len(payload)) + payload


def ler_pacote(sock: socket.socket) -> bytes:
    tamanho = 0
    shift = 0
    while True:
        byte = sock.recv(1)
        if not byte:
            raise ConnectionError("Conexão encerrada")
        tamanho |= (byte[0] & 0x7F) << shift
        if not byte[0] & 0x80:
            break
        shift += 7
        if shift >= 35:
            raise ValueError("Tamanho inválido")

    if tamanho > MAX_PACOTE_MC:
        raise ValueError("Pacote grande demais")

    dados = bytearray()
    while len(dados) < tamanho:
        parte = sock.recv(min(4096, tamanho - len(dados)))
        if not parte:
            raise ConnectionError("Pacote incompleto")
        dados.extend(parte)
    return bytes(dados)


def consultar_servidor(host: str, porta: int, timeout: float = TIMEOUT_MC) -> Optional[dict]:
    """
    Pergunta o status a um servidor Minecraft (versão, jogadores...).
    Serve para dois usos: ler os dados da partida local e testar se o túnel
    realmente leva até o Minecraft. Retorna None em qualquer falha.
    """
    try:
        with socket.create_connection((host, porta), timeout=timeout) as sock:
            sock.settimeout(timeout)
            host_bytes = host.encode("utf-8")
            handshake = (
                criar_varint(0)
                + criar_varint(PROTOCOLO_MC)
                + criar_varint(len(host_bytes)) + host_bytes
                + struct.pack(">H", porta)
                + criar_varint(1)          # próximo estado: status
            )
            sock.sendall(criar_pacote(handshake))
            sock.sendall(criar_pacote(criar_varint(0)))   # pedido de status

            pacote = ler_pacote(sock)
            pacote_id, offset = ler_varint(pacote)
            if pacote_id != 0:
                return None
            tamanho, offset = ler_varint(pacote, offset)
            status = json.loads(pacote[offset:offset + tamanho].decode("utf-8"))
            return status if isinstance(status, dict) else None
    except (OSError, ValueError):   # inclui timeout, JSON inválido, etc.
        return None


def testar_tunel(url: str) -> bool:
    """
    Teste REAL do túnel: faz o ping do Minecraft passando pelo endereço
    público do Pinggy. Se responder, o caminho todo está funcionando
    (ssh vivo não basta: o túnel pode existir e estar inutilizável).
    """
    destino = separar_endereco(url)
    if not destino:
        return False
    return consultar_servidor(destino[0], destino[1], TIMEOUT_TESTE_TUNEL) is not None


# =============================================================================
# DETECÇÃO DE PARTIDAS LAN
# =============================================================================

def interpretar_anuncio(mensagem: str):
    """Lê '[MOTD]...[/MOTD][AD]porta[/AD]' e devolve {motd, porta} ou None."""
    motd = re.search(r"\[MOTD\](.*?)\[/MOTD\]", mensagem)
    porta = re.search(r"\[AD\](\d+)\[/AD\]", mensagem)
    if not motd or not porta:
        return None
    porta = int(porta.group(1))
    if not 1 <= porta <= 65535:
        return None
    return {"motd": limpar_texto(motd.group(1), 120), "porta": porta}


class MonitorLan:
    """
    Thread que escuta os anúncios multicast do Minecraft e guarda quando cada
    partida foi vista pela última vez. O laço principal só consulta o resultado.
    """

    def __init__(self):
        self._jogos = {}                       # (ip, porta) -> dados
        self._lock = threading.Lock()
        self._parar = threading.Event()
        self._thread = None
        self._sock = None
        self._ips_locais = obter_ips_locais()
        self._ips_em = time.time()

    def iniciar(self):
        self._sock = self._abrir_socket()      # falha aqui = erro claro na partida do programa
        self._thread = threading.Thread(target=self._ouvir, daemon=True, name="lan")
        self._thread.start()

    def parar(self):
        self._parar.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass

    def _abrir_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", PORTA_MULTICAST))
        for ip in self._ips_locais:             # entra no grupo em cada interface
            if ip == "127.0.0.1":
                continue
            try:
                grupo = socket.inet_aton(GRUPO_MULTICAST) + socket.inet_aton(ip)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, grupo)
            except OSError:
                pass
        sock.settimeout(1)
        return sock

    def _ouvir(self):
        while not self._parar.is_set():
            try:
                dados, (ip_origem, _) = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if self._parar.is_set():
                    break
                log.warning("Problema ao escutar a rede local; tentando de novo...")
                time.sleep(2)
                try:                              # rede mudou? reabre o socket
                    self._sock.close()
                    self._ips_locais = obter_ips_locais()
                    self._sock = self._abrir_socket()
                except OSError:
                    pass
                continue

            agora = time.time()
            if agora - self._ips_em > 30:         # IP pode mudar (Wi-Fi, etc.)
                self._ips_locais = obter_ips_locais()
                self._ips_em = agora

            # SEGURANÇA: só aceita anúncios deste computador.
            if ip_origem not in self._ips_locais:
                continue
            try:
                anuncio = interpretar_anuncio(dados.decode("utf-8"))
            except UnicodeDecodeError:
                continue
            if not anuncio:
                continue

            with self._lock:
                self._jogos[(ip_origem, anuncio["porta"])] = {
                    "ip": ip_origem,
                    "porta": anuncio["porta"],
                    "motd": anuncio["motd"],
                    "visto": agora,
                }
                for chave in [k for k, j in self._jogos.items() if agora - j["visto"] > 300]:
                    del self._jogos[chave]

    def jogo_atual(self, porta_preferida: Optional[int] = None) -> Optional[dict]:
        """
        Partida anunciada nos últimos LAN_TIMEOUT s. Se a porta preferida ainda
        estiver ativa, fica com ela (evita pular entre dois mundos abertos).
        """
        agora = time.time()
        with self._lock:
            ativos = [dict(j) for j in self._jogos.values() if agora - j["visto"] <= LAN_TIMEOUT]
        if not ativos:
            return None
        if porta_preferida is not None:
            for jogo in ativos:
                if jogo["porta"] == porta_preferida:
                    return jogo
        return max(ativos, key=lambda j: j["visto"])


# =============================================================================
# TÚNEL PINGGY (via ssh)
# =============================================================================

URL_RE = re.compile(r"tcp://[a-zA-Z0-9.-]+:\d+")
# remove cores/cursor (CSI) e links de terminal (OSC) que o Pinggy usa na tela dele
ANSI_RE = re.compile(
    r"\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)|\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])"
)


class PinggyTunnel:
    """
    Mantém UM túnel TCP do Pinggy apontando para a porta local informada.
    Se o ssh terminar (60 min do plano grátis, queda de rede...), abre outro
    com intervalo progressivo. Nunca existe mais de um processo ssh por vez.

      .url               endereço atual ('tcp://x.pinggy-free.link:1234') ou None
      .falhas_seguidas   tentativas seguidas que não conseguiram abrir
      .restart()         derruba e recria o túnel
      .set_port(p)       troca a porta local (recria o túnel)
      .stop()            encerra de vez
    """

    def __init__(self, port: int, backoff=BACKOFF, connect_timeout: float = 30):
        self.port = port
        self.backoff = backoff
        self.connect_timeout = connect_timeout
        self.falhas_seguidas = 0

        self._url = None
        self._process = None
        self._thread = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._restart_now = threading.Event()
        self._askpass_dir = None
        self._askpass = None

    # ---------- API pública ----------

    @property
    def url(self) -> Optional[str]:
        return self._url

    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="pinggy")
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._kill_process()
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=10)       # garante que o ssh antigo morreu
        self._url = None
        self._remover_askpass()

    def restart(self):
        self._url = None                 # o endereço antigo deixa de valer na hora
        self._restart_now.set()
        self._kill_process()

    def set_port(self, port: int):
        if port != self.port:
            self.port = port
            self.restart()

    # ---------- internos ----------

    def _command(self):
        return [
            "ssh",
            "-p", "443",
            # Sem verificação da chave do servidor (como no script original): o túnel
            # não carrega senhas nem dados sensíveis, e evita a pergunta "yes/no".
            "-o", "StrictHostKeyChecking=no",
            "-o", f"UserKnownHostsFile={os.devnull}",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",    # ssh sai sozinho ~90 s após perder a rede
            "-o", "ExitOnForwardFailure=yes",
            "-o", "NumberOfPasswordPrompts=1",
            "-R", f"0:127.0.0.1:{self.port}",
            "tcp@free.pinggy.io",
        ]

    def _criar_askpass(self) -> str:
        """
        O ssh pede a senha direto no console (stdin=DEVNULL não resolve), então
        usamos o SSH_ASKPASS: um mini-programa que responde "senha vazia".
        Fica numa pasta temporária PRIVADA (mkdtemp), para que outro usuário
        do computador não consiga trocar o arquivo.
        """
        if self._askpass and os.path.exists(self._askpass):
            return self._askpass
        self._askpass_dir = tempfile.mkdtemp(prefix="minelan_")
        if sys.platform == "win32":
            caminho = os.path.join(self._askpass_dir, "askpass.bat")
            conteudo = "@echo off\r\necho.\r\n"
        else:
            caminho = os.path.join(self._askpass_dir, "askpass.sh")
            conteudo = '#!/bin/sh\necho ""\n'
        with open(caminho, "w", newline="") as f:
            f.write(conteudo)
        if sys.platform != "win32":
            os.chmod(caminho, 0o700)
        self._askpass = caminho
        return caminho

    def _remover_askpass(self):
        if self._askpass_dir:
            shutil.rmtree(self._askpass_dir, ignore_errors=True)
        self._askpass_dir = None
        self._askpass = None

    def _kill_process(self):
        with self._lock:
            proc = self._process
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _run_once(self):
        """Roda UM túnel até ele terminar. Retorna (obteve_endereco, segundos_no_ar)."""
        env = os.environ.copy()
        env["SSH_ASKPASS"] = self._criar_askpass()
        env["SSH_ASKPASS_REQUIRE"] = "force"     # ssh 8.4+: usa o askpass mesmo com console
        env.setdefault("DISPLAY", "minelan:0")   # ssh antigos só usam askpass com DISPLAY

        proc = subprocess.Popen(                 # lista de argumentos, sem shell
            self._command(),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        with self._lock:
            self._process = proc

        got_url = False
        inicio = time.time()

        def watchdog():                           # não apareceu endereço a tempo
            if not got_url and proc.poll() is None:
                log.warning("Pinggy não respondeu a tempo.")
                try:
                    proc.terminate()
                except OSError:
                    pass

        timer = threading.Timer(self.connect_timeout, watchdog)
        timer.daemon = True
        timer.start()

        bruto = ""
        try:
            # O Pinggy desenha uma "tela" quase sem quebras de linha: lemos em blocos.
            # Também precisa ler até o fim, senão o buffer do ssh enche e trava.
            while True:
                bloco = proc.stdout.read1(4096)
                if not bloco or self._stop.is_set():
                    break
                if got_url:
                    continue
                bruto = (bruto + bloco.decode("utf-8", errors="replace"))[-8000:]
                match = URL_RE.search(ANSI_RE.sub("", bruto))
                if match:
                    got_url = True
                    inicio = time.time()
                    self._url = match.group(0)
                    self.falhas_seguidas = 0
                    log.info("Túnel criado: %s", self._url)
        finally:
            timer.cancel()
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        if not got_url:
            resto = ANSI_RE.sub("", bruto).strip()
            if resto:
                log.warning("Resposta do ssh: %s", resto[-300:])
        return got_url, time.time() - inicio

    def _esperar(self, segundos: float):
        """Espera, mas acorda na hora se pedirem para parar ou reiniciar."""
        fim = time.monotonic() + segundos
        while not self._stop.is_set() and time.monotonic() < fim:
            if self._restart_now.is_set():
                self._restart_now.clear()
                self.falhas_seguidas = 0
                return
            self._stop.wait(0.5)

    def _loop(self):
        while not self._stop.is_set():
            try:
                got_url, duracao = self._run_once()
            except Exception:                     # nunca deixa a thread morrer
                log.exception("Erro inesperado ao abrir o túnel")
                got_url, duracao = False, 0

            self._url = None
            if self._stop.is_set():
                break
            if self._restart_now.is_set():        # restart/troca de porta: reabre já
                self._restart_now.clear()
                self.falhas_seguidas = 0
                continue

            if got_url and duracao >= 60:
                self.falhas_seguidas = 0
                espera = self.backoff[0]
                log.info("Túnel encerrado após %d min (limite do plano grátis). Abrindo outro...",
                         duracao // 60)
            else:
                self.falhas_seguidas += 1
                espera = self.backoff[min(self.falhas_seguidas - 1, len(self.backoff) - 1)]
                motivo = f"caiu com {int(duracao)}s" if got_url else "não abriu"
                log.warning("Túnel %s. Nova tentativa em %ds.", motivo, espera)
            self._esperar(espera)


# =============================================================================
# COMUNICAÇÃO COM O SITE
# =============================================================================

@dataclass
class Resposta:
    tipo: str                    # "ok" | "rejeitado" (4xx) | "servidor" (5xx/429) | "rede"
    codigo: Optional[int]
    mensagem: str

    @property
    def ok(self) -> bool:
        return self.tipo == "ok"


class ClienteSite:
    """Fala com o backend (POST = heartbeat, DELETE = remover partida)."""

    def __init__(self, url: str):
        partes = urlsplit(url)
        local = partes.hostname in ("localhost", "127.0.0.1")
        if partes.scheme != "https" and not local:     # SEGURANÇA: só HTTPS
            raise ValueError("A URL do site precisa usar https://")
        self.url = url

    def enviar(self, payload: dict) -> Resposta:
        return self._requisitar("POST", payload)

    def remover(self) -> Resposta:
        return self._requisitar("DELETE")

    @staticmethod
    def _extrair_msg(dados: bytes) -> str:
        try:
            corpo = json.loads(dados.decode("utf-8"))
            if isinstance(corpo, dict):
                return str(corpo.get("error") or corpo.get("message") or "")[:200]
        except ValueError:
            pass
        return dados.decode("utf-8", errors="replace")[:200]

    def _requisitar(self, metodo: str, payload: Optional[dict] = None) -> Resposta:
        corpo = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.url, data=corpo, method=metodo,
            headers={"Content-Type": "application/json", "User-Agent": "MineLAN-Host/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_HTTP) as resp:
                return Resposta("ok", resp.status, self._extrair_msg(resp.read(LIMITE_RESPOSTA_HTTP)))
        except urllib.error.HTTPError as erro:
            try:
                dados = erro.read(LIMITE_RESPOSTA_HTTP)
            except Exception:
                dados = b""
            # 4xx (exceto 408/429) = o site entendeu e recusou os dados; retentar não adianta.
            tipo = "rejeitado" if 400 <= erro.code < 500 and erro.code not in (408, 429) else "servidor"
            return Resposta(tipo, erro.code, self._extrair_msg(dados) or str(erro.reason))
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as erro:
            return Resposta("rede", None, str(erro))


# =============================================================================
# ORQUESTRADOR (máquina de estados)
# =============================================================================

class Estado(Enum):
    WAITING_LAN = auto()
    DETECTING = auto()
    CREATING_TUNNEL = auto()
    ONLINE = auto()
    RECONNECTING = auto()
    STOPPING = auto()


class HostMinecraft:
    def __init__(self, site: ClienteSite, lan: Optional[MonitorLan] = None):
        self.site = site
        self.lan = lan or MonitorLan()
        self.tunel: Optional[PinggyTunnel] = None
        self.estado = None

        self.jogo = None            # {ip, porta, motd, visto}
        self.info = None            # últimos dados lidos do Minecraft
        self.registrada = False     # o site (provavelmente) tem a nossa partida

        # contadores
        self.falhas_lan = 0
        self.falhas_tunel = 0
        self.falhas_site = 0
        self.tentativas_deteccao = 0

        # próximos horários (time.monotonic)
        self.t_lan = 0.0
        self.t_tunel = 0.0
        self.t_hb = 0.0
        self.t_remocao = 0.0
        self.t_aviso = 0.0
        self.ultimo_teste_ok = float("-inf")

        self._url_conhecida = None
        self._url_desde = None
        self._parar = threading.Event()

    # ---------- ciclo de vida ----------

    def solicitar_parada(self):
        self._parar.set()

    def executar(self):
        self.lan.iniciar()
        self._mudar_estado(Estado.WAITING_LAN)
        while not self._parar.is_set():
            try:
                self._tick()
            except Exception:                    # um erro inesperado não derruba o programa
                log.exception("Erro inesperado no laço principal")
            self._parar.wait(TICK)

    def finalizar(self):
        """Chamado ao sair (Ctrl+C): derruba o túnel e remove a partida do site."""
        log.info("Encerrando...")
        self._limpar(tentativas=3)
        self.lan.parar()

    def _tick(self):
        agora = time.monotonic()
        if self.estado is Estado.WAITING_LAN:
            self._tick_waiting(agora)
        elif self.estado is Estado.DETECTING:
            self._tick_detecting(agora)
        elif self.estado in (Estado.CREATING_TUNNEL, Estado.RECONNECTING):
            self._tick_aguardando_tunel(agora)
        elif self.estado is Estado.ONLINE:
            self._tick_online(agora)
        elif self.estado is Estado.STOPPING:
            self._tick_stopping()

    def _mudar_estado(self, novo: Estado):
        if novo is self.estado:
            return
        antigo = self.estado.name if self.estado else "-"
        log.info("Estado: %s -> %s", antigo, novo.name)
        self.estado = novo
        self.t_lan = 0.0
        if novo is Estado.WAITING_LAN:
            log.info("Nenhuma partida aberta. No Minecraft: ESC > Abrir para LAN > Iniciar Mundo LAN.")

    # ---------- WAITING_LAN / DETECTING ----------

    def _tick_waiting(self, agora: float):
        if self.registrada and agora >= self.t_remocao:     # remoção que ficou pendente
            self.t_remocao = agora + INTERVALO_SEM_INTERNET
            self._remover_do_site()
        if agora < self.t_lan:
            return
        self.t_lan = agora + INTERVALO_LAN
        jogo = self.lan.jogo_atual()
        if jogo:
            self.jogo = jogo
            self.info = None
            self.falhas_lan = 0
            self.tentativas_deteccao = 0
            log.info("Partida LAN encontrada na porta %d.", jogo["porta"])
            self._mudar_estado(Estado.DETECTING)

    def _tick_detecting(self, agora: float):
        if agora < self.t_lan:
            return
        self.t_lan = agora + INTERVALO_LAN
        jogo = self.lan.jogo_atual(self.jogo["porta"])
        if not jogo:                                   # o anúncio sumiu antes de começarmos
            self._mudar_estado(Estado.WAITING_LAN)
            return
        self.jogo = jogo
        info = self._coletar_info()
        if not info:
            self.tentativas_deteccao += 1
            log.info("Consultando o servidor do Minecraft... (tentativa %d)", self.tentativas_deteccao)
            return
        self.info = info
        log.info("Partida: '%s' | host: %s | versão %s | jogadores %d/%d",
                 info["nome"], info["jogador"] or "?", info["versao"],
                 info["players_online"], info["players_max"])
        self.tunel = PinggyTunnel(self.jogo["porta"]).start()   # único ponto que cria túnel
        self._mudar_estado(Estado.CREATING_TUNNEL)

    # ---------- CREATING_TUNNEL / RECONNECTING ----------

    def _tick_aguardando_tunel(self, agora: float):
        self._verificar_lan(agora)
        if self.estado not in (Estado.CREATING_TUNNEL, Estado.RECONNECTING):
            return

        if self.registrada and agora >= self.t_remocao:     # partida não deve ficar listada
            self.t_remocao = agora + INTERVALO_SEM_INTERNET
            self._remover_do_site()

        url = self.tunel.url
        if url != self._url_conhecida:
            self._url_conhecida = url
            self._url_desde = agora if url else None

        if not url:
            self._avisar_espera_tunel(agora)
            return
        if agora < self.t_tunel:
            return
        self.t_tunel = agora + 3

        if testar_tunel(url):
            log.info("Túnel acessível. Publicando a partida...")
            self.falhas_tunel = 0
            self.ultimo_teste_ok = agora
            self._mudar_estado(Estado.ONLINE)
            self._heartbeat(agora)
        elif not internet_ok():
            log.warning("Sem internet. Aguardando a conexão voltar...")
        elif agora - self._url_desde > LIMITE_TUNEL_INACESSIVEL:
            log.warning("O túnel não ficou acessível em %ds; recriando.", LIMITE_TUNEL_INACESSIVEL)
            self.tunel.restart()
        else:
            log.info("Aguardando o túnel ficar acessível...")

    def _avisar_espera_tunel(self, agora: float):
        """Mensagem periódica explicando por que ainda não há túnel."""
        if agora < self.t_aviso:
            return
        self.t_aviso = agora + 30
        if not internet_ok():
            log.warning("Sem internet. O túnel será recriado quando a conexão voltar.")
        elif self.tunel.falhas_seguidas >= 2:
            log.warning("O Pinggy parece estar offline ou instável. Ele é essencial para criar "
                        "os túneis; seguimos tentando com intervalo progressivo. "
                        "Se persistir, tente novamente mais tarde.")
        else:
            log.info("Aguardando o túnel do Pinggy...")

    # ---------- ONLINE ----------

    def _tick_online(self, agora: float):
        self._verificar_lan(agora)
        if self.estado is not Estado.ONLINE:
            return
        if agora >= self.t_tunel:
            self.t_tunel = agora + INTERVALO_TUNEL
            self._verificar_tunel(agora)
            if self.estado is not Estado.ONLINE:
                return
        if agora >= self.t_hb:
            self._heartbeat(agora)

    def _verificar_tunel(self, agora: float) -> bool:
        """Testa o túnel de verdade. Se estiver quebrado, remove a partida e recria."""
        url = self.tunel.url
        if not url:
            self._tunel_indisponivel("o túnel caiu e está sendo recriado")
            return False
        if testar_tunel(url):
            self.falhas_tunel = 0
            self.ultimo_teste_ok = agora
            return True
        if not internet_ok():
            log.warning("Sem internet no momento; o túnel não pôde ser testado.")
            return False
        self.falhas_tunel += 1
        log.warning("Teste do túnel falhou (%d/%d).", self.falhas_tunel, FALHAS_PARA_REINICIAR)
        if self.falhas_tunel >= FALHAS_PARA_REINICIAR:
            self.tunel.restart()
            self._tunel_indisponivel("o túnel parou de responder")
        return False

    def _tunel_indisponivel(self, motivo: str):
        """Ninguém consegue entrar: tira a partida da lista e passa a reconectar."""
        log.warning("Partida indisponível: %s.", motivo)
        self.falhas_tunel = 0
        if self.registrada:
            self._remover_do_site()
        self.t_remocao = time.monotonic() + INTERVALO_SEM_INTERNET
        self._mudar_estado(Estado.RECONNECTING)

    # ---------- heartbeat ----------

    def _heartbeat(self, agora: float):
        """
        Antes de CADA envio: relê os dados do Minecraft e confere o túnel,
        para publicar o IP e os jogadores mais recentes.
        """
        info = self._coletar_info()
        if info:
            self.info = info
        elif self.info:
            log.warning("Não consegui consultar o Minecraft; usando os últimos dados conhecidos.")
        else:
            self.t_hb = agora + INTERVALO_LAN
            return

        if agora - self.ultimo_teste_ok > 5 and not self._verificar_tunel(agora):
            self.t_hb = agora + 3          # (se virou RECONNECTING, reenviamos ao voltar)
            return
        url = self.tunel.url
        if not url:
            return

        payload = {
            "nome": self.info["nome"],
            "versao": self.info["versao"],
            "tunnel": url.replace("tcp://", "", 1),
            "players_online": self.info["players_online"],
            "players_max": self.info["players_max"],
        }
        resp = self.site.enviar(payload)

        if resp.ok:
            primeira = not self.registrada
            self.registrada = True
            self.falhas_site = 0
            self.t_hb = agora + INTERVALO_HEARTBEAT
            log.info("%s: '%s' %d/%d | %s | %s",
                     "Partida publicada" if primeira else "Heartbeat enviado",
                     payload["nome"], payload["players_online"], payload["players_max"],
                     payload["versao"], payload["tunnel"])
        elif resp.codigo == 409:
            # Túnel ainda registrado por outro IP (ex.: seu IP público mudou).
            # O registro antigo expira sozinho em alguns minutos: tenta de novo logo.
            log.warning("O site ainda tem este túnel registrado por outro IP. Nova tentativa em 10s.")
            self.t_hb = agora + 10
        elif resp.tipo == "rejeitado":
            log.error("O site recusou os dados (%s): %s", resp.codigo, resp.mensagem)
            self.t_hb = agora + INTERVALO_HEARTBEAT
        else:
            self._falha_site(agora, resp)

    def _falha_site(self, agora: float, resp: Resposta):
        """Site fora do ar ou sem internet: o túnel continua aberto e repetimos o envio."""
        self.falhas_site += 1
        if not internet_ok():
            atraso = INTERVALO_SEM_INTERNET
            log.warning("Sem internet. Heartbeat pausado; nova tentativa em %ds.", atraso)
        else:
            atraso = BACKOFF[min(self.falhas_site - 1, len(BACKOFF) - 1)]
            log.warning("Site indisponível (%s). Túnel mantido; nova tentativa em %ds.",
                        resp.mensagem or resp.codigo, atraso)
        self.t_hb = agora + atraso

    # ---------- LAN fechada / porta trocada ----------

    def _verificar_lan(self, agora: float):
        if agora < self.t_lan:
            return
        self.t_lan = agora + INTERVALO_LAN

        atual = self.lan.jogo_atual(self.jogo["porta"])
        if atual and atual["porta"] == self.jogo["porta"]:
            self.jogo = atual                      # atualiza o MOTD
            self.falhas_lan = 0
            return
        if atual:                                  # a antiga sumiu e há outra: porta mudou
            self._trocar_porta(atual)
            return

        # Sem anúncio recente: confirma consultando o servidor antes de decidir.
        if consultar_servidor(self.jogo["ip"], self.jogo["porta"]) is not None:
            self.falhas_lan = 0
            return
        self.falhas_lan += 1
        log.info("Anúncio LAN sumiu e o servidor não responde (%d/%d).",
                 self.falhas_lan, CONFIRMACOES_FECHAMENTO)
        if self.falhas_lan >= CONFIRMACOES_FECHAMENTO:
            log.info("Partida encerrada.")
            self._mudar_estado(Estado.STOPPING)

    def _trocar_porta(self, novo: dict):
        log.info("A porta do Minecraft mudou (%d -> %d). Recriando o túnel.",
                 self.jogo["porta"], novo["porta"])
        self.jogo = novo
        self.info = None
        self.falhas_lan = 0
        if self.registrada:
            self._remover_do_site()                 # o endereço antigo não serve mais
        self.tunel.set_port(novo["porta"])          # mata o túnel antigo e abre outro
        self.t_remocao = time.monotonic() + INTERVALO_SEM_INTERNET
        self._mudar_estado(Estado.RECONNECTING)

    # ---------- STOPPING / limpeza ----------

    def _tick_stopping(self):
        self._limpar(tentativas=3)
        self.jogo = None
        self.info = None
        self._mudar_estado(Estado.WAITING_LAN)

    def _limpar(self, tentativas: int):
        """Derruba o túnel e remove a partida do site (com algumas tentativas)."""
        if self.tunel:
            self.tunel.stop()
            self.tunel = None
        self._url_conhecida = None
        self._url_desde = None
        for i in range(tentativas):
            if not self.registrada or self._remover_do_site():
                break
            if i < tentativas - 1:
                time.sleep(1.5)
        if self.registrada:
            log.warning("Não consegui avisar o site agora; ele remove a partida sozinho "
                        "após alguns minutos sem heartbeat.")
            self.t_remocao = time.monotonic() + INTERVALO_SEM_INTERNET

    def _remover_do_site(self) -> bool:
        resp = self.site.remover()
        if resp.ok:
            self.registrada = False
            log.info("Partida removida da lista pública.")
            return True
        log.warning("Não consegui remover a partida do site (%s).", resp.mensagem or resp.codigo)
        return False

    # ---------- dados do Minecraft ----------

    def _coletar_info(self) -> Optional[dict]:
        """Lê nome, versão e jogadores direto do servidor local."""
        status = consultar_servidor(self.jogo["ip"], self.jogo["porta"])
        if not status:
            return None
        jogador, mundo = separar_motd(self.jogo["motd"])
        jogadores = status.get("players") if isinstance(status.get("players"), dict) else {}
        versao = status.get("version") if isinstance(status.get("version"), dict) else {}

        maximo = inteiro_seguro(jogadores.get("max"), 1, 100, 8)
        online = min(inteiro_seguro(jogadores.get("online"), 0, 100, 0), maximo)
        return {
            "nome": limpar_texto(mundo, 60) or "Mundo sem nome",
            "jogador": limpar_texto(jogador, 40) if jogador else None,
            "versao": sanitizar_versao(versao.get("name")),
            "players_online": online,
            "players_max": maximo,
        }


# =============================================================================
# PROGRAMA PRINCIPAL
# =============================================================================

def garantir_instancia_unica() -> socket.socket:
    """Duas cópias criariam túneis duplicados e brigariam pela mesma partida."""
    trava = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        trava.bind(("127.0.0.1", PORTA_TRAVA))
    except OSError:
        print("O MineLAN Host já está aberto em outra janela. Feche-o antes de abrir de novo.")
        sys.exit(1)
    return trava            # precisa ficar referenciado até o programa terminar


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    for fluxo in (sys.stdout, sys.stderr):           # evita travar com acentos no console
        try:
            fluxo.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    if not shutil.which("ssh"):
        log.error("O cliente OpenSSH (ssh) não foi encontrado. No Windows: Configurações > "
                  "Aplicativos > Recursos opcionais > Cliente OpenSSH.")
        sys.exit(1)

    _trava = garantir_instancia_unica()
    host = HostMinecraft(ClienteSite(API_URL))

    def ao_receber_sinal(*_):
        host.solicitar_parada()

    for nome in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, nome):
            signal.signal(getattr(signal, nome), ao_receber_sinal)

    log.info("MineLAN Host iniciado. Site: %s", API_URL)
    log.info("Pressione CTRL+C para encerrar (a partida é removida do site).")
    try:
        host.executar()
    except OSError as erro:
        log.error("Não foi possível escutar a rede local (porta %d): %s", PORTA_MULTICAST, erro)
    finally:
        host.finalizar()


if __name__ == "__main__":
    main()
