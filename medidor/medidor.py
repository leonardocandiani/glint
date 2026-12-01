#!/usr/bin/env python3
"""Cálculo do medidor de consumo da barra (zero IA, só leitura).

Lê o que o claude-account já grava em ~/.config/claude-account (measure.json,
autoswitch.log, cota-vigia.log, policy.json) e produz um arquivo pequeno,
medidor.json, que a barra lê sem parsear log nenhum.

Para cada conta: % de 7d, reset, ritmo dos últimos 6 h (média das subidas nas
leituras do autoswitch) e se ela chega a 100% antes do reset. Da soma das
contas só repassa o que o cota-vigia já calculou (livre, ritmo_dia, seca_h), sem
recalcular com outra regra.

Uso: medidor.py            grava o medidor.json (escrita atômica)
     medidor.py --stdout   imprime o JSON em vez de gravar
"""
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

JANELA_RITMO_H = 6
MIN_AMOSTRAS = 4
MIN_SPAN_H = 1.5
QUEDA_RESET_PP = 3.0
FRESCO_MEDIDA_S = 900
FRESCO_AMOSTRA_S = 900
FRESCO_VIGIA_S = 1200
LIMITE_PCT = 100.0
CAUDA_LOG_BYTES = 262144


def cfg_dir():
    return Path(os.environ.get("GLINT_ACCOUNT_DIR") or Path.home() / ".config" / "claude-account")


def arquivo_saida():
    env = os.environ.get("GLINT_MEDIDOR_FILE")
    return Path(env) if env else Path.home() / ".claude" / ".cache" / "medidor.json"


def ler_json(caminho):
    try:
        with open(caminho) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ler_cauda(caminho, nbytes=CAUDA_LOG_BYTES):
    try:
        with open(caminho, "rb") as f:
            f.seek(0, os.SEEK_END)
            tam = f.tell()
            f.seek(max(0, tam - nbytes))
            bruto = f.read()
    except OSError:
        return []
    linhas = bruto.decode("utf-8", errors="replace").splitlines()
    return linhas[1:] if tam > nbytes else linhas


def epoch_iso(txt):
    return dt.datetime.strptime(txt, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


_LINHA = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) active=")
_CONTA = re.compile(r"([\w.-]+)=\[(\w+)/5h=([\d.]*)/7d=([\d.]*)\]")
_ORDEM = re.compile(r"order=([\w.,-]+)")


def parse_log(linhas, papeis_policy=None):
    """[(epoch, {conta: pct_7d})] das linhas do autoswitch.

    `pref=` e `fall=` são papéis, não nomes: o nome é o que sobra do `order=`
    depois de tirar as contas citadas por nome (sobrando exatamente duas, na ordem).
    Se a conta não fecha, vale o que a policy.json diz (papeis_policy).
    """
    saida = []
    for ln in linhas:
        m = _LINHA.match(ln)
        if not m:
            continue
        pares = _CONTA.findall(ln)
        if not pares:
            continue
        ordem = (_ORDEM.search(ln) or [None, ""])[1].split(",")
        explicitas = {n for n, *_ in pares if n not in ("pref", "fall")}
        sobra = [n for n in ordem if n and n not in explicitas]
        papel = dict(zip(("pref", "fall"), sobra)) if len(sobra) == 2 else dict(papeis_policy or {})
        uso = {}
        for nome, _status, _u5, u7 in pares:
            nome = papel.get(nome, nome) if nome in ("pref", "fall") else nome
            if nome in ("pref", "fall") or u7 == "":
                continue
            uso[nome] = round(float(u7) * 100, 4)
        if uso:
            saida.append((epoch_iso(m.group(1)), uso))
    return saida


def serie_conta(amostras, conta, agora, janela_h=JANELA_RITMO_H):
    """[(horas, pct)] da conta na janela, só depois da última queda (reset)."""
    corte = agora - janela_h * 3600
    pontos = [(t, u[conta]) for t, u in amostras if t >= corte and conta in u]
    inicio = 0
    for i in range(1, len(pontos)):
        if pontos[i - 1][1] - pontos[i][1] >= QUEDA_RESET_PP:
            inicio = i
    return [((t - agora) / 3600, p) for t, p in pontos[inicio:]]


def ritmo_pp_h(serie):
    """Pontos percentuais por hora: soma das subidas entre leituras seguidas dividida
    pelo tempo coberto, a mesma conta do cota-vigia. Média simples de propósito: uma
    conta parada que só sobe no fim da janela tem de ler o ritmo recente, e uma reta
    de mínimos quadrados achata essa subida. None sem base."""
    span = serie[-1][0] - serie[0][0] if serie else 0
    if len(serie) < MIN_AMOSTRAS or span < MIN_SPAN_H:
        return None
    subidas = sum(max(0.0, b[1] - a[1]) for a, b in zip(serie, serie[1:]))
    return subidas / span


def projeta(pct, reset_ts, ritmo, agora):
    """Veredito de 7d: fim projetado, reserva e dia em que bate 100%. None sem dado."""
    if pct is None or ritmo is None or not reset_ts or reset_ts <= agora:
        return None
    falta_h = (reset_ts - agora) / 3600
    fim = pct + ritmo * falta_h
    esgota = fim >= LIMITE_PCT
    em_h = None
    if esgota:
        em_h = 0.0 if pct >= LIMITE_PCT else (LIMITE_PCT - pct) / ritmo
    reserva = max(-99, round(LIMITE_PCT - fim))
    dia = None
    if em_h is not None:
        dia = time.strftime("%d/%m", time.localtime(agora + em_h * 3600))
    return {"esgota": esgota, "reserva": reserva, "esgota_em_h": em_h, "dia": dia}


def contas_fora(cfg, agora):
    """Contas que o vigia tira da soma: vetadas e em quarentena (mesma regra dele)."""
    politica = ler_json(cfg / "policy.json") or {}
    fora = {c: "vetada" for c in politica.get("vetadas") or []}
    quar = ler_json(cfg / "autoswitch-quarantine.json") or {}
    for c, q in quar.items():
        if isinstance(q, dict) and (q.get("until") or 0) > agora:
            fora[c] = "quarentena"
    return fora


def calcula_contas(cfg, agora):
    med = ler_json(cfg / "measure.json") or {}
    perfis = med.get("profiles") or {}
    try:
        idade_med = agora - epoch_iso(med["measured_at"])
    except (KeyError, ValueError, TypeError):
        idade_med = None
    politica = ler_json(cfg / "policy.json") or {}
    papeis = {k: politica[v] for k, v in (("pref", "preferred"), ("fall", "fallback")) if politica.get(v)}
    amostras = parse_log(ler_cauda(cfg / "autoswitch.log"), papeis)
    fora = contas_fora(cfg, agora)
    contas = {}
    for nome, p in perfis.items():
        pct = p.get("util_7d") if idade_med is not None and idade_med < FRESCO_MEDIDA_S else None
        reset = p.get("reset_7d")
        serie = serie_conta(amostras, nome, agora)
        if pct is None and serie and agora + serie[-1][0] * 3600 >= agora - FRESCO_AMOSTRA_S:
            pct = serie[-1][1]
        ritmo = ritmo_pp_h(serie)
        if serie and agora + serie[-1][0] * 3600 < agora - FRESCO_AMOSTRA_S:
            ritmo = None
        veredito = projeta(pct, reset, ritmo, agora) or {}
        estado = fora.get(nome) or ("sem_medicao" if pct is None else "sem_ritmo" if ritmo is None else "ok")
        contas[nome] = {
            "pct": pct,
            "reset": reset,
            "ritmo_pp_h": None if ritmo is None else round(ritmo, 3),
            "esgota": veredito.get("esgota"),
            "reserva": veredito.get("reserva"),
            "esgota_em_h": None if veredito.get("esgota_em_h") is None else round(veredito["esgota_em_h"], 1),
            "dia": veredito.get("dia"),
            "estado": estado,
        }
    return contas


_VIGIA = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) livre=([\d.]+) ritmo_dia=([\d.]+) seca_h=(None|[\d.]+)")


def soma_vigia(cfg, agora):
    """Última linha do cota-vigia.log; None se ausente, ilegível ou velha."""
    for ln in reversed(ler_cauda(cfg / "cota-vigia.log", 4096)):
        m = _VIGIA.match(ln)
        if not m:
            continue
        em = epoch_iso(m.group(1))
        if agora - em > FRESCO_VIGIA_S:
            return None
        seca = None if m.group(4) == "None" else float(m.group(4))
        return {"em": em, "livre": float(m.group(2)), "ritmo_dia": float(m.group(3)), "seca_h": seca}
    return None


def snapshot(agora=None):
    agora = time.time() if agora is None else agora
    cfg = cfg_dir()
    return {"gerado_em": int(agora), "contas": calcula_contas(cfg, agora), "soma": soma_vigia(cfg, agora)}


def grava_atomico(caminho, obj):
    caminho = Path(caminho)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    tmp = caminho.with_name(f".{caminho.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    os.replace(tmp, caminho)


def main(argv):
    if argv not in ([], ["--stdout"]):
        print("error: argumento desconhecido\ncode: USO\nhelp: medidor.py [--stdout]")
        return 2
    try:
        snap = snapshot()
        if argv:
            print(json.dumps(snap, ensure_ascii=False, indent=1))
        else:
            grava_atomico(arquivo_saida(), snap)
    except Exception as e:
        print(f"error: {e!r}\ncode: EXEC")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
