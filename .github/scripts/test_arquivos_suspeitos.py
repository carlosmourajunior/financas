"""Um caso positivo por regra: se uma edição quebrar a detecção, o check falha.

Os trechos suspeitos são montados em pedaços para este arquivo não acusar a si mesmo.
"""
import importlib.util
import json
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    'arquivos_suspeitos', Path(__file__).with_name('arquivos-suspeitos.py'))
alvo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(alvo)


def motivos(nome, dados):
    return ' | '.join(alvo.examinar(nome, dados))


class Suspeitos(unittest.TestCase):
    def test_js_disfarcado_de_fonte_e_de_imagem(self):
        for nome in ('a.eot', 'a.woff2', 'a.ttf', 'a.png', 'a.jpg', 'a.pdf'):
            with self.subTest(nome):
                self.assertIn('de verdade', motivos(nome, b'const x = require("http"); ' * 5))

    def test_tarefa_que_roda_ao_abrir_a_pasta(self):
        self.assertIn('VS Code', motivos('.vscode/tasks.json', b'{"runOn": "folderOpen"}'))
        self.assertIn('VS Code', motivos('app/.vscode/settings.json', b'{"runOn": "folderOpen"}'))

    def test_executavel_do_windows(self):
        self.assertIn('Windows', motivos('tools/x.EXE', b'MZ'))
        self.assertIn('Windows', motivos('push.bat', b'git push'))

    def test_gancho_do_npm(self):
        pacote = json.dumps({'scripts': {'postinstall': 'node x.js'}}).encode()
        self.assertIn('postinstall', motivos('frontend/package.json', pacote))

    def test_pacote_npm_ilegivel(self):
        self.assertIn('inválido', motivos('package.json', b'{nada'))

    def test_binario_compilado(self):
        self.assertIn('compilado', motivos('x/__pycache__/a.cpython-313.pyc', b'\0'))

    def test_codigo_ofuscado(self):
        self.assertIn('ofuscado', motivos('a.js', b'var _0x' + b'1a2b=1'))
        self.assertIn('ofuscado', motivos('a.js', b'eval(' + b'atob("eA"))'))
        self.assertIn('ofuscado', motivos('a.py', b'exec(' + b'base64.b64decode(x))'))

    def test_caractere_invisivel(self):
        self.assertIn('invisível', motivos('a.py', 'x = 1 \u202e'.encode()))

    def test_linha_longa(self):
        self.assertIn('linha com mais', motivos('a.ts', b'a' * 5001))


class Legitimos(unittest.TestCase):
    def test_nao_acusa(self):
        casos = {
            'a.png': b'\x89PNG\r\n\x1a\n',
            'png-salvo-como.jpg': b'\x89PNG\r\n\x1a\n',
            'a.woff2': b'wOF2' + b'\0' * 40,
            'a.eot': b'\0' * 34 + b'LP' + b'\0' * 10,
            'a.py': 'print("ação")'.encode(),
            'lib.min.js': b'a' * 9000,
            'package.json': b'{"scripts": {"build": "vite build"}}',
            '.vscode/settings.json': b'{"editor.tabSize": 2}',
        }
        for nome, dados in casos.items():
            with self.subTest(nome):
                self.assertEqual(motivos(nome, dados), '')


if __name__ == '__main__':
    unittest.main()
