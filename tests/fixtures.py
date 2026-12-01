"""Dados sintéticos do medidor, sempre relativos a agora (o gate de frescor usa o relógio)."""
import json
import time
from pathlib import Path

ORDEM = "conta-a,conta-b,conta-c,conta-d,conta-e"


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def linha_autoswitch(ts, pref, fall, extras=None, ordem=ORDEM, ativa="conta-b"):
    """Uma linha do autoswitch.log; uso em fração (0.88 = 88%), None = sem medição."""
    def par(nome, v):
        return f"{nome}=[unmeasurable/5h=/7d=]" if v is None else f"{nome}=[allowed/5h=/7d={v:.2f}]"
    partes = [par("pref", pref), par("fall", fall)] + [par(n, v) for n, v in (extras or {}).items()]
    return f"{iso(ts)} active={ativa} decision={ativa} reason=fallback_still_has_room " + " ".join(partes) + f" order={ordem}"


def escreve_cenario(cfg, agora, contas, curvas=None, medida_idade_s=60, vigia=None, vigia_idade_s=60):
    """Monta um diretório de claude-account.

    contas: {nome: (pct_agora, ritmo_pp_h, reset_em_h)}; o log tem uma linha por 5 min nas últimas 6 h,
    linear a partir do ritmo, ou dado por curvas[nome](horas_atrás) em pontos percentuais. conta-a e conta-b são pref e fall (como na máquina real).
    """
    cfg = Path(cfg)
    (cfg / "profiles").mkdir(parents=True, exist_ok=True)
    (cfg / "profiles" / "nativo.json").write_text(json.dumps({"name": "conta-b", "type": "native_archive"}))
    (cfg / "policy.json").write_text(json.dumps({"preferred": "conta-a", "fallback": "conta-b", "vetadas": []}))
    (cfg / "active").write_text("conta-b\n")
    perfis = {}
    for nome, (pct, _ritmo, reset_h) in contas.items():
        perfis[nome] = {"status": "allowed" if pct is not None else "unmeasurable", "util_5h": None, "reset_5h": None,
                        "util_7d": pct, "reset_7d": None if pct is None else int(agora + reset_h * 3600)}
    (cfg / "measure.json").write_text(json.dumps({"measured_at": iso(agora - medida_idade_s), "profiles": perfis, "history": {}}))
    linhas = []
    for i in range(73, -1, -1):
        t = agora - i * 300
        def uso(nome):
            pct, ritmo, _ = contas.get(nome, (None, 0, 0))
            if pct is None:
                return None
            if curvas and nome in curvas:
                return curvas[nome](i * 300 / 3600) / 100
            return max(0.0, pct - ritmo * (i * 300 / 3600)) / 100
        extras = {n: uso(n) for n in contas if n not in ("conta-a", "conta-b")}
        ordem = ",".join(["conta-a", "conta-b"] + list(extras))
        linhas.append(linha_autoswitch(t, uso("conta-a"), uso("conta-b"), extras, ordem=ordem))
    (cfg / "autoswitch.log").write_text("\n".join(linhas) + "\n")
    if vigia is not None:
        livre, ritmo_dia, seca = vigia
        (cfg / "cota-vigia.log").write_text(
            f"{iso(agora - vigia_idade_s - 300)} livre=2.00 ritmo_dia=1.00 seca_h=48.0 recomenda=None\n"
            f"{iso(agora - vigia_idade_s)} livre={livre:.2f} ritmo_dia={ritmo_dia:.2f} seca_h={seca} recomenda=None\n")
