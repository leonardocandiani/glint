"""A barra (zsh) contra o medidor.json: roda o script de verdade com HOME temporário."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "medidor"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
import medidor  # noqa: E402

BARRA = RAIZ / "statusline-command.sh"
ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;[^\x1b]*\x1b\\")
RELOGIO = re.compile(r"\d\d/\d\d \d\d:\d\d")


@unittest.skipUnless(shutil.which("zsh") and shutil.which("jq"), "precisa de zsh e jq")
class Barra(unittest.TestCase):
    def dias(self, horas):
        """Dia (dd/mm) aceito para um esgotamento daqui a `horas`: o ritmo medido tem resolucao de 1 ponto."""
        d = {time.strftime("%d/%m", time.localtime(self.agora + (horas + delta) * 3600)) for delta in (-2, 0, 2)}
        return "(" + "|".join(sorted(d)) + ")"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        cache = self.home / ".claude" / ".cache"
        cache.mkdir(parents=True)
        agora = int(time.time())
        (cache / "claude-latest-version").write_text(f"9.9.9 {agora}\n")
        (cache / "claude-status").write_text(f"none||{agora}\n")
        (cache / "net-latency").write_text(f"100|{agora}\n")
        self.cfg = self.tmp / "cfg"
        self.agora = time.time()
        self.medidor_json = self.tmp / "medidor.json"

    def tearDown(self):
        self._tmp.cleanup()

    def cenario(self, contas, vigia=None, **kw):
        fixtures.escreve_cenario(self.cfg, self.agora, contas, vigia=vigia, **kw)

    def gera_medidor(self, agora=None):
        os.environ["GLINT_ACCOUNT_DIR"] = str(self.cfg)
        try:
            medidor.grava_atomico(self.medidor_json, medidor.snapshot(self.agora if agora is None else agora))
        finally:
            del os.environ["GLINT_ACCOUNT_DIR"]

    def barra(self, com_medidor=True):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
        env.update(HOME=str(self.home), GLINT_ACCOUNT_DIR=str(self.cfg), GLINT_NO_LINKS="1", TERM="xterm",
                   GLINT_MEDIDOR_FILE=str(self.medidor_json if com_medidor else self.tmp / "nao-existe.json"))
        payload = json.dumps({"model": {"display_name": "Opus"}, "workspace": {"current_dir": str(self.tmp)}})
        r = subprocess.run(["zsh", str(BARRA)], input=payload, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return RELOGIO.sub("", ANSI.sub("", r.stdout)).strip()

    def test_folgada_fica_como_hoje(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (5, 0.1, 100.25)}, vigia=(3.0, 0.5, 90.0))
        self.gera_medidor()
        self.assertEqual(self.barra(), self.barra(com_medidor=False))

    def test_esgota_antes_do_reset_mostra_reserva_negativa_e_dia(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (60, 1.0, 80.25)}, vigia=(3.0, 0.5, 90.0))
        self.gera_medidor()
        sem, com = self.barra(com_medidor=False), self.barra()
        padrao = r"−4[01]% " + self.dias(40)
        self.assertRegex(com, padrao)
        self.assertNotRegex(sem, padrao)
        self.assertLessEqual(len(com) - len(sem), 12)

    def test_conta_parada_que_so_sobe_no_fim_mostra_o_dia(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (13, 0, 83.25)}, vigia=(3.0, 0.5, 90.0),
                     curvas={"conta-b": lambda h: 13 * max(0.0, 1 - h / 1.5)})
        self.gera_medidor()
        com = self.barra()
        self.assertRegex(com, r"−\d+% " + self.dias(40))
        self.assertNotRegex(self.barra(com_medidor=False), r"−\d+% \d\d/\d\d")

    def test_soma_abaixo_de_48h_mostra_horizonte(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (5, 0.1, 100.25)}, vigia=(1.88, 1.5, 30.0))
        self.gera_medidor()
        sem, com = self.barra(com_medidor=False), self.barra()
        self.assertIn("30h", com)
        self.assertNotIn("30h", sem)
        self.assertLessEqual(len(com) - len(sem), 12)

    def test_soma_acima_de_48h_nao_aparece(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (5, 0.1, 100.25)}, vigia=(3.0, 0.5, 60.0))
        self.gera_medidor()
        self.assertEqual(self.barra(), self.barra(com_medidor=False))

    def test_esgota_e_soma_juntos_cabem_em_12_a_mais(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (60, 1.0, 80.25)}, vigia=(0.9, 1.5, 12.0))
        self.gera_medidor()
        sem, com = self.barra(com_medidor=False), self.barra()
        self.assertIn("12h", com)
        self.assertLessEqual(len(com) - len(sem), 12)

    def test_arquivo_ausente_nao_quebra(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (60, 1.0, 80.25)}, vigia=(1.0, 1.5, 12.0))
        self.assertEqual(self.barra(), self.barra(com_medidor=False))

    def test_arquivo_velho_nao_vira_numero_atual(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (60, 1.0, 80.25)}, vigia=(1.0, 1.5, 12.0))
        self.gera_medidor(agora=self.agora - 1200)
        self.assertEqual(self.barra(), self.barra(com_medidor=False))

    def test_vigia_velho_some_so_o_horizonte(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (60, 1.0, 80.25)}, vigia=(1.0, 1.5, 12.0), vigia_idade_s=1500)
        self.gera_medidor()
        com = self.barra()
        self.assertNotIn("12h", com)
        self.assertRegex(com, r"−4[01]%")

    def test_json_corrompido_nao_quebra(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (60, 1.0, 80.25)})
        self.medidor_json.write_text("{nao e json")
        self.assertEqual(self.barra(), self.barra(com_medidor=False))

    def test_conta_sem_medicao_nao_ganha_veredito(self):
        self.cenario({"conta-a": (10, 0.1, 80.25), "conta-b": (None, 0, 0)}, vigia=(3.0, 0.5, 90.0))
        self.gera_medidor()
        self.assertEqual(self.barra(), self.barra(com_medidor=False))


if __name__ == "__main__":
    unittest.main()
