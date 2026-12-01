#!/usr/bin/env python3
"""Agregador do medidor (zero IA, só leitura de ~/.claude/projects).

Faz duas coisas a cada rodada do launchd:
  1. grava o medidor.json (cálculo por conta, ver medidor.py);
  2. soma o uso por projeto nas últimas 5 h e no dia civil local e grava
     uso-por-projeto.json.

O ranking é PROPORÇÃO DE TOKENS, não % da cota: o peso real de cada modelo na
cota do plano não é público. Soma-se input + output + criação de cache; a leitura
de cache fica de fora porque, crua, domina qualquer ranking.

Lê só jsonl com mtime recente e deduplica por message.id + requestId (o mesmo
turno é gravado várias vezes enquanto a resposta chega; vale a gravação final).
"""
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import medidor

TOP = 5
JANELA_5H_S = 5 * 3600
METRICA = "tokens = input + output + criação de cache (leitura de cache excluída); proporção de tokens, não % da cota"


def arquivo_uso():
    env = os.environ.get("GLINT_USO_FILE")
    return Path(env) if env else Path.home() / ".claude" / ".cache" / "uso-por-projeto.json"


def arquivo_estado():
    env = os.environ.get("GLINT_USO_ESTADO")
    return Path(env) if env else Path.home() / ".claude" / ".cache" / "uso-estado.json"


def pasta_projetos():
    env = os.environ.get("CLAUDE_PROJECTS_DIR")
    return Path(env) if env else Path.home() / ".claude" / "projects"


def meia_noite_local(agora):
    t = time.localtime(agora)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def arquivos_recentes(base, corte):
    achados = []
    for padrao in ("*/*.jsonl", "*/*/subagents/*.jsonl"):
        for p in base.glob(padrao):
            try:
                if p.stat().st_mtime >= corte:
                    achados.append(p)
            except OSError:
                continue
    return achados


def epoch_ts(txt):
    try:
        return dt.datetime.fromisoformat(txt.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def nome_projeto(cwd, pasta_jsonl):
    if cwd:
        return os.path.basename(cwd.rstrip("/")) or cwd
    return pasta_jsonl


def chave_turno(o, msg, caminho, posicao):
    if msg.get("id") and o.get("requestId"):
        return f"{msg['id']}|{o['requestId']}"
    return f"uuid|{o.get('uuid') or posicao}|{caminho}"


def le_arquivo(p, inicio, corte, turnos):
    """Lê p a partir de `inicio` só até a última quebra de linha; devolve o novo offset."""
    pasta = p.parent.name if p.parent.name != "subagents" else p.parent.parent.parent.name
    with open(p, "rb") as f:
        f.seek(inicio)
        bruto = f.read()
    fim = bruto.rfind(b"\n") + 1
    for i, ln in enumerate(bruto[:fim].decode("utf-8", errors="replace").splitlines()):
        if '"usage"' not in ln:
            continue
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        msg = o.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        t = epoch_ts(o.get("timestamp"))
        if t is None or t < corte:
            continue
        u = msg["usage"]
        saida = u.get("output_tokens") or 0
        tokens = (u.get("input_tokens") or 0) + saida + (u.get("cache_creation_input_tokens") or 0)
        k = chave_turno(o, msg, p, f"{inicio}:{i}")
        anterior = turnos.get(k)
        if anterior is None or saida >= anterior[3]:
            turnos[k] = [t, nome_projeto(o.get("cwd"), pasta), tokens, saida]
    return inicio + fim


def le_turnos(arquivos, corte, estado):
    """Atualiza `estado` ({"arquivos": {caminho: offset}, "turnos": {chave: [t, projeto, tokens, saida]}})
    lendo só o que cresceu desde a rodada anterior. Arquivo menor que o offset foi reescrito: relê do início."""
    offsets, turnos = estado.setdefault("arquivos", {}), estado.setdefault("turnos", {})
    for k in [k for k, v in turnos.items() if v[0] < corte]:
        del turnos[k]
    vistos = set()
    for p in arquivos:
        chave = str(p)
        vistos.add(chave)
        try:
            tam = p.stat().st_size
        except OSError:
            continue
        inicio = offsets.get(chave, 0)
        if tam < inicio:
            inicio = 0
        if tam == inicio:
            continue
        try:
            offsets[chave] = le_arquivo(p, inicio, corte, turnos)
        except OSError:
            continue
    for k in [k for k in offsets if k not in vistos]:
        del offsets[k]
    return turnos


def ranking(turnos, desde):
    por = {}
    for t, proj, tokens, _ in turnos.values():
        if t >= desde:
            por[proj] = por.get(proj, 0) + tokens
    total = sum(por.values())
    ordem = sorted(por.items(), key=lambda kv: -kv[1])[:TOP]
    return {
        "total_tokens": total,
        "projetos": [{"projeto": k, "tokens": v, "pct_tokens": round(100 * v / total, 1) if total else 0.0} for k, v in ordem],
    }


def agrega(base, agora, estado=None):
    dia_ini = meia_noite_local(agora)
    corte = min(dia_ini, agora - JANELA_5H_S)
    arquivos = arquivos_recentes(base, corte)
    turnos = le_turnos(arquivos, corte, {} if estado is None else estado)
    return {
        "gerado_em": int(agora),
        "metrica": METRICA,
        "arquivos_lidos": len(arquivos),
        "janela_5h": ranking(turnos, agora - JANELA_5H_S),
        "janela_dia": ranking(turnos, dia_ini),
    }


def main(argv):
    if argv:
        print("error: argumento desconhecido\ncode: USO\nhelp: agregador.py (sem argumentos)")
        return 2
    try:
        agora = time.time()
        medidor.grava_atomico(medidor.arquivo_saida(), medidor.snapshot(agora))
        estado = medidor.ler_json(arquivo_estado())
        if not isinstance(estado, dict) or estado.get("versao") != 1:
            estado = {"versao": 1}
        medidor.grava_atomico(arquivo_uso(), agrega(pasta_projetos(), agora, estado))
        medidor.grava_atomico(arquivo_estado(), estado)
    except Exception as e:
        print(f"error: {e!r}\ncode: EXEC")
        return 1
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main(sys.argv[1:]))
