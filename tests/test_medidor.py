import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "medidor"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agregador  # noqa: E402
import fixtures  # noqa: E402
import medidor  # noqa: E402

USO = RAIZ / "medidor" / "claude-account-uso"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = self.tmp / "cfg"
        self.agora = time.time()
        self._env = dict(os.environ)
        os.environ["GLINT_ACCOUNT_DIR"] = str(self.cfg)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()


class ParseLog(unittest.TestCase):
    def test_papeis_pref_e_fall_viram_nomes_pelo_order(self):
        ln = ("2026-12-01T13:59:02Z active=conta-b decision=x reason=y pref=[allowed/5h=/7d=0.88] "
              "fall=[allowed/5h=/7d=0.10] conta-c=[allowed/5h=/7d=0.07] conta-e=[unmeasurable/5h=/7d=] "
              "conta-d=[allowed/5h=/7d=0.05] order=conta-a,conta-b,conta-c,conta-d,conta-e")
        (_, uso), = medidor.parse_log([ln])
        self.assertEqual(uso, {"conta-a": 88.0, "conta-b": 10.0, "conta-c": 7.0, "conta-d": 5.0})

    def test_order_com_reserva_na_frente_nao_troca_os_papeis(self):
        ln = ("2026-12-01T13:59:02Z active=conta-d decision=x reason=y pref=[allowed/5h=/7d=0.50] "
              "fall=[allowed/5h=/7d=0.20] conta-c=[allowed/5h=/7d=0.07] conta-e=[unmeasurable/5h=/7d=] "
              "conta-d=[allowed/5h=/7d=0.05] order=conta-c,conta-d,conta-a,conta-b,conta-e")
        (_, uso), = medidor.parse_log([ln])
        self.assertEqual((uso["conta-a"], uso["conta-b"]), (50.0, 20.0))

    def test_linha_de_bg_restart_e_lixo_sao_ignorados(self):
        self.assertEqual(medidor.parse_log(["claude-account: bg-restart: algo", "", "2026-12-01T13:59:02Z active=x"]), [])


class Ritmo(unittest.TestCase):
    def test_queda_de_reset_corta_a_serie(self):
        agora = 10_000_000.0
        am = [(agora - h * 3600, {"a": p}) for h, p in [(5, 80), (4, 90), (3, 2), (2, 3), (1, 4), (0.1, 5)]]
        serie = medidor.serie_conta(am, "a", agora)
        self.assertEqual([round(p) for _, p in serie], [2, 3, 4, 5])

    def test_sem_base_nao_ha_ritmo(self):
        self.assertIsNone(medidor.ritmo_pp_h([(-1, 1), (0, 2)]))
        self.assertIsNone(medidor.ritmo_pp_h([(-1.0, 1), (-0.8, 2), (-0.5, 3), (0, 4)]))

    def test_ritmo_linear_e_clamp_em_zero(self):
        self.assertAlmostEqual(medidor.ritmo_pp_h([(-4, 10), (-3, 11), (-2, 12), (-1, 13), (0, 14)]), 1.0)
        self.assertEqual(medidor.ritmo_pp_h([(-4, 14), (-3, 14), (-2, 14), (0, 14)]), 0.0)

    def test_projeta(self):
        agora = 1_800_000_000.0
        v = medidor.projeta(60, agora + 80 * 3600, 1.0, agora)
        self.assertTrue(v["esgota"])
        self.assertEqual(v["reserva"], -40)
        self.assertAlmostEqual(v["esgota_em_h"], 40.0)
        self.assertEqual(v["dia"], time.strftime("%d/%m", time.localtime(agora + 40 * 3600)))
        folga = medidor.projeta(5, agora + 100 * 3600, 0.1, agora)
        self.assertFalse(folga["esgota"])
        self.assertEqual((folga["reserva"], folga["dia"]), (85, None))
        self.assertIsNone(medidor.projeta(5, agora - 10, 0.1, agora))
        self.assertIsNone(medidor.projeta(None, agora + 10, 0.1, agora))


class Contas(Base):
    def contas(self):
        return medidor.snapshot(self.agora)["contas"]

    def test_folgada_esgota_e_conta_sem_medicao(self):
        fixtures.escreve_cenario(self.cfg, self.agora, {
            "conta-a": (88, 0.2, 80), "conta-b": (60, 1.0, 80),
            "conta-c": (7, 0.0, 150), "conta-d": (5, 0.1, 150), "conta-e": (None, 0, 0)})
        c = self.contas()
        self.assertFalse(c["conta-d"]["esgota"])
        self.assertGreaterEqual(c["conta-d"]["reserva"], 25)
        self.assertTrue(c["conta-b"]["esgota"])
        self.assertAlmostEqual(c["conta-b"]["reserva"], -40, delta=2)
        self.assertAlmostEqual(c["conta-b"]["ritmo_pp_h"], 1.0, places=1)
        self.assertTrue(c["conta-a"]["esgota"])
        self.assertEqual(c["conta-e"]["estado"], "sem_medicao")
        self.assertIsNone(c["conta-e"]["esgota"])

    def test_conta_parada_que_so_sobe_no_fim_le_o_ritmo_recente(self):
        # 0% por 4,5 h e 0 a 13% na ultima hora e meia: a media das 6 h e 2,2 pp/h e esgota em ~40 h.
        # Uma reta de minimos quadrados daria ~1 pp/h e diria "folga" (13 + 1 * 83 h = 96%).
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (10, 0.1, 80), "conta-b": (13, 0, 83)},
                                 curvas={"conta-b": lambda h: 13 * max(0.0, 1 - h / 1.5)})
        c = self.contas()["conta-b"]
        self.assertAlmostEqual(c["ritmo_pp_h"], 13 / 6, delta=0.1)
        self.assertTrue(c["esgota"])
        self.assertAlmostEqual(c["esgota_em_h"], (100 - 13) / (13 / 6), delta=2)
        self.assertEqual(c["dia"], time.strftime("%d/%m", time.localtime(self.agora + c["esgota_em_h"] * 3600)))

    def test_vetada_aparece_no_estado(self):
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (10, 0.1, 80), "conta-b": (10, 0.1, 80), "conta-d": (5, 0.1, 80)})
        pol = json.loads((self.cfg / "policy.json").read_text())
        pol["vetadas"] = ["conta-d"]
        (self.cfg / "policy.json").write_text(json.dumps(pol))
        self.assertEqual(self.contas()["conta-d"]["estado"], "vetada")

    def test_medida_velha_cai_para_a_ultima_amostra_do_log(self):
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (10, 0.1, 80), "conta-b": (60, 1.0, 80)}, medida_idade_s=3600)
        c = self.contas()["conta-b"]
        self.assertEqual(c["pct"], 60.0)
        self.assertTrue(c["esgota"])

    def test_medida_e_log_velhos_nao_dao_numero(self):
        fixtures.escreve_cenario(self.cfg, self.agora - 7200, {"conta-a": (10, 0.1, 80), "conta-b": (60, 1.0, 80)}, medida_idade_s=60)
        c = self.contas()["conta-b"]
        self.assertIsNone(c["pct"])
        self.assertIsNone(c["esgota"])
        self.assertEqual(c["estado"], "sem_medicao")

    def test_arquivos_ausentes_nao_quebram(self):
        self.cfg.mkdir()
        snap = medidor.snapshot(self.agora)
        self.assertEqual(snap["contas"], {})
        self.assertIsNone(snap["soma"])


class Soma(Base):
    def test_vigia_fresco_velho_ausente(self):
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (10, 0.1, 80)}, vigia=(1.88, 1.5, 30.0))
        s = medidor.soma_vigia(self.cfg, self.agora)
        self.assertEqual((s["livre"], s["ritmo_dia"], s["seca_h"]), (1.88, 1.5, 30.0))
        self.assertIsNone(medidor.soma_vigia(self.cfg, self.agora + 3600))
        (self.cfg / "cota-vigia.log").unlink()
        self.assertIsNone(medidor.soma_vigia(self.cfg, self.agora))

    def test_seca_none_vira_null(self):
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (10, 0.1, 80)}, vigia=(3.0, 0.5, "None"))
        self.assertIsNone(medidor.soma_vigia(self.cfg, self.agora)["seca_h"])


class Escrita(Base):
    def test_grava_atomico_sem_sobra(self):
        alvo = self.tmp / "sub" / "medidor.json"
        medidor.grava_atomico(alvo, {"a": 1})
        self.assertEqual(json.loads(alvo.read_text()), {"a": 1})
        self.assertEqual([p.name for p in alvo.parent.iterdir()], ["medidor.json"])


def turno(ts, msg_id, req, saida, entrada=10, criacao=0, leitura=0, cwd="/x/proj-a"):
    return json.dumps({"type": "assistant", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts)), "cwd": cwd,
                       "requestId": req, "message": {"id": msg_id, "usage": {
                           "input_tokens": entrada, "output_tokens": saida,
                           "cache_creation_input_tokens": criacao, "cache_read_input_tokens": leitura}}})


class Agregador(Base):
    def test_dedupe_cache_read_fora_subagent_e_arquivo_velho(self):
        base = self.tmp / "projects"
        (base / "-p-a").mkdir(parents=True)
        (base / "-p-a" / "s1" / "subagents").mkdir(parents=True)
        agora = time.time()
        (base / "-p-a" / "s1.jsonl").write_text("\n".join([
            turno(agora - 600, "m1", "r1", 5),
            turno(agora - 600, "m1", "r1", 50, criacao=100, leitura=999999),
            turno(agora - 7 * 3600, "m2", "r2", 1000, cwd="/x/proj-b"),
            "linha quebrada", ""]))
        (base / "-p-a" / "s1" / "subagents" / "a.jsonl").write_text(turno(agora - 300, "m3", "r3", 20, entrada=0, cwd="/x/proj-b") + "\n")
        velho = base / "-p-a" / "velho.jsonl"
        velho.write_text(turno(agora - 600, "m9", "r9", 777777) + "\n")
        os.utime(velho, (agora - 5 * 86400, agora - 5 * 86400))
        r = agregador.agrega(base, agora)
        proj = {p["projeto"]: p["tokens"] for p in r["janela_5h"]["projetos"]}
        self.assertEqual(proj, {"proj-a": 10 + 50 + 100, "proj-b": 20})
        self.assertEqual(r["arquivos_lidos"], 2)
        self.assertIn("não % da cota", r["metrica"])
        self.assertAlmostEqual(sum(p["pct_tokens"] for p in r["janela_5h"]["projetos"]), 100.0, places=0)

    def test_dia_inclui_o_que_a_janela_de_5h_nao(self):
        base = self.tmp / "projects"
        (base / "-p-a").mkdir(parents=True)
        agora = time.time()
        meia = agregador.meia_noite_local(agora)
        antes = max(meia + 60, agora - 20000) if agora - meia > 20000 else None
        if antes is None:
            self.skipTest("menos de 5 h de dia decorrido: janelas se confundem")
        (base / "-p-a" / "s.jsonl").write_text(turno(antes, "m1", "r1", 500) + "\n")
        r = agregador.agrega(base, agora)
        self.assertEqual(r["janela_5h"]["total_tokens"], 0)
        self.assertEqual(r["janela_dia"]["total_tokens"], 510)


class AgregadorIncremental(Base):
    def setUp(self):
        super().setUp()
        self.base = self.tmp / "projects"
        (self.base / "-p-a").mkdir(parents=True)
        self.arq = self.base / "-p-a" / "s.jsonl"
        self.agora = time.time()

    def tokens(self, r):
        return {p["projeto"]: p["tokens"] for p in r["janela_5h"]["projetos"]}

    def test_so_le_o_que_cresceu_e_bate_com_a_leitura_completa(self):
        a = self.agora
        self.arq.write_text(turno(a - 900, "m1", "r1", 5) + "\n")
        estado = {}
        self.assertEqual(self.tokens(agregador.agrega(self.base, a, estado)), {"proj-a": 15})
        antes = estado["arquivos"][str(self.arq)]
        with open(self.arq, "a") as f:
            f.write(turno(a - 600, "m1", "r1", 50) + "\n" + turno(a - 300, "m2", "r2", 7, cwd="/x/proj-b") + "\n")
        inc = agregador.agrega(self.base, a, estado)
        self.assertGreater(estado["arquivos"][str(self.arq)], antes)
        self.assertEqual(self.tokens(inc), {"proj-a": 60, "proj-b": 17})
        self.assertEqual(self.tokens(agregador.agrega(self.base, a, {})), self.tokens(inc))

    def test_linhas_sem_id_nem_uuid_nao_colapsam(self):
        a = self.agora
        sem = lambda ts, n: json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts)), "cwd": "/x/proj-a",
                                        "message": {"usage": {"input_tokens": n, "output_tokens": 1}}})
        self.arq.write_text(sem(a - 60, 10) + "\n" + sem(a - 30, 20) + "\n")
        self.assertEqual(self.tokens(agregador.agrega(self.base, a, {})), {"proj-a": 32})

    def test_linha_incompleta_fica_para_a_proxima_rodada(self):
        a = self.agora
        linha = turno(a - 300, "m1", "r1", 5)
        self.arq.write_text(linha[:40])
        estado = {}
        self.assertEqual(self.tokens(agregador.agrega(self.base, a, estado)), {})
        self.arq.write_text(linha + "\n")
        self.assertEqual(self.tokens(agregador.agrega(self.base, a, estado)), {"proj-a": 15})

    def test_arquivo_menor_e_relido_do_inicio_e_turno_antigo_sai_da_janela(self):
        a = self.agora
        self.arq.write_text(turno(a - 300, "m1", "r1", 500) + "\n")
        estado = {}
        agregador.agrega(self.base, a, estado)
        self.arq.write_text(turno(a - 200, "m2", "r2", 1) + "\n")
        self.assertEqual(self.tokens(agregador.agrega(self.base, a, estado)), {"proj-a": 510 + 11})  # o turno já contado fica; o novo entra
        self.assertEqual(self.tokens(agregador.agrega(self.base, a + 2 * 86400, estado)), {})


class ComandoUso(Base):
    def roda(self, *args):
        env = dict(os.environ, GLINT_USO_FILE=str(self.tmp / "uso.json"))
        return subprocess.run([sys.executable, str(USO), *args], capture_output=True, text=True, env=env)

    def test_saida_toon_e_codigos_de_saida(self):
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (88, 0.2, 80), "conta-b": (60, 1.0, 80), "conta-e": (None, 0, 0)},
                                 vigia=(1.88, 1.5, 30.0))
        medidor.grava_atomico(self.tmp / "uso.json", agregador.agrega(self.tmp / "nada", self.agora))
        r = self.roda()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("contas[3]{conta,uso_7d_pct,reset_7d,ritmo_pp_h,esgota_antes_do_reset,esgota_em,estado}:", r.stdout)
        self.assertRegex(r.stdout, r"conta-b\*,60,.*,sim,\d\d/\d\d,ok")
        self.assertIn("seca_em_h: 30", r.stdout)
        self.assertIn("não % da cota", r.stdout)
        self.assertEqual(r.stderr, "")

    def test_flag_desconhecida_e_exit_2(self):
        r = self.roda("--limitx", "5")
        self.assertEqual(r.returncode, 2)
        self.assertIn("code: USO", r.stdout)

    def test_help_exit_0(self):
        self.assertEqual(self.roda("--help").returncode, 0)

    def test_sem_medida_exit_1_e_cache_ausente_nao_quebra(self):
        self.cfg.mkdir()
        r = self.roda()
        self.assertEqual((r.returncode, "SEM_MEDIDA" in r.stdout), (1, True))
        fixtures.escreve_cenario(self.cfg, self.agora, {"conta-a": (10, 0.1, 80)})
        r = self.roda()
        self.assertEqual(r.returncode, 0)
        self.assertIn("soma: indisponível", r.stdout)
        self.assertIn("projetos: indisponível", r.stdout)


if __name__ == "__main__":
    unittest.main()
