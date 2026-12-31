#!/usr/bin/env python3
"""Procura sinais de arquivo malicioso no que está versionado.

    arquivos-suspeitos.py [pasta]

Nasceu do ataque de nov/2026 (FisioPilatesApp, PR #45): JavaScript ofuscado escondido numa "fonte"
.eot e uma tarefa do VS Code que rodava sozinha ao abrir a pasta. Só lê bytes,
nunca executa nem importa o que examina. Sai com 1 se achar algo.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

# Qualquer imagem serve para qualquer extensão de imagem: PNG salvo como .jpg é
# descuido comum; o que importa é não ser código.
IMAGEM = [b'\x89PNG', b'\xff\xd8\xff', b'GIF8', b'RIFF', b'\x00\x00\x01\x00']
ASSINATURAS = {
    '.png': IMAGEM, '.jpg': IMAGEM, '.jpeg': IMAGEM, '.gif': IMAGEM, '.webp': IMAGEM, '.ico': IMAGEM,
    '.woff': [b'wOFF'], '.woff2': [b'wOF2'], '.otf': [b'OTTO', b'\x00\x01\x00\x00'],
    '.ttf': [b'\x00\x01\x00\x00', b'true', b'ttcf'], '.pdf': [b'%PDF'],
}
EXECUTAVEIS = {'.exe', '.dll', '.scr', '.msi', '.bat', '.cmd', '.vbs', '.ps1', '.jar', '.lnk', '.hta'}
COMPILADOS = {'.pyc', '.pyo', '.class', '.so', '.dylib', '.wasm'}
CODIGO = {'.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.py', '.sh', '.html'}
GANCHOS_NPM = {'preinstall', 'install', 'postinstall', 'prepare'}
# Caracteres que mudam a ordem ou somem da tela: o revisor lê um código, roda outro.
INVISIVEIS = re.compile('[\u202a-\u202e\u2066-\u2069\u200b\u2060]')
OFUSCADO = re.compile(r'_0x[0-9a-f]{4,}|eval\s*\(\s*(?:atob|unescape|String\.fromCharCode)|exec\s*\(\s*(?:base64|zlib|marshal)')
LINHA_LONGA = 5000
GERADO = re.compile(r'(^|/)staticfiles/|\.min\.')  # minificado tem linha longa mesmo
# Conferidos à mão. Ao incluir um aqui, explique por quê.
CONHECIDOS = set()


def examinar(nome, dados):
    ext = Path(nome).suffix.lower()
    base = Path(nome).name
    if ext in EXECUTAVEIS and nome not in CONHECIDOS:
        yield 'executável ou script do Windows versionado'
    if ext in COMPILADOS:
        yield 'binário compilado: não dá para revisar no PR'
    if ext in ASSINATURAS and dados and not any(dados.startswith(a) for a in ASSINATURAS[ext]):
        yield f'o conteúdo não é um {ext} de verdade'
    # O .eot guarda a assinatura (0x504C) no byte 34, não no início.
    if ext == '.eot' and dados[34:36] != b'LP':
        yield 'o conteúdo não é um .eot de verdade'

    if '.vscode/' in f'/{nome}' and b'folderOpen' in dados:
        yield 'tarefa do VS Code que roda sozinha ao abrir a pasta'
    if base == 'package.json' and 'node_modules/' not in nome:
        try:
            scripts = json.loads(dados).get('scripts', {})
        except ValueError:
            yield 'package.json inválido'
        else:
            for gancho in sorted(GANCHOS_NPM & set(scripts)):
                yield f'script "{gancho}" roda sozinho no npm install'

    if ext in CODIGO:
        texto = dados.decode('utf-8', 'replace')
        if INVISIVEIS.search(texto):
            yield 'caractere invisível ou que inverte o texto'
        if OFUSCADO.search(texto):
            yield 'padrão de código ofuscado'
        if not GERADO.search(nome) and any(len(linha) > LINHA_LONGA for linha in texto.splitlines()):
            yield f'linha com mais de {LINHA_LONGA} caracteres'


def main():
    raiz = Path(sys.argv[1] if len(sys.argv) > 1 else '.')
    nomes = subprocess.run(
        ['git', '-C', str(raiz), 'ls-files', '-z'], check=True, capture_output=True,
    ).stdout.decode('utf-8', 'surrogateescape').split('\0')
    achados = 0
    for nome in filter(None, nomes):
        caminho = raiz / nome
        if caminho.is_symlink() or not caminho.is_file():
            continue
        for motivo in examinar(nome, caminho.read_bytes()):
            achados += 1
            print(f'{nome}: {motivo}')
    print(f'{achados} sinal(is) suspeito(s).')
    return 1 if achados else 0


if __name__ == '__main__':
    sys.exit(main())
