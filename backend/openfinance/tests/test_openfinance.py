from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from financas.models import Cartao, Categoria, Conta, Lancamento, criar_categorias_padrao
from openfinance import conversao, pluggy
from openfinance.models import Vinculo

Usuario = get_user_model()

LIGADO = {
    "PLUGGY_CLIENT_ID": "id",
    "PLUGGY_CLIENT_SECRET": "segredo",
    "PLUGGY_ITEM_IDS": ["item-1"],
    "PLUGGY_USUARIOS": ["eu@exemplo.com"],
}

CONTAS = {
    "results": [
        {"id": "cc-1", "type": "BANK", "subtype": "CHECKING_ACCOUNT", "name": "Nu Pagamentos S.A. - Instituição de Pagamento", "number": "1234-5", "balance": 1520.35},
        {
            "id": "cartao-1",
            "type": "CREDIT",
            "subtype": "CREDIT_CARD",
            "name": "platinum",
            "number": "5555",
            "balance": 300,
            "creditData": {"creditLimit": 5000, "balanceDueDate": "2026-11-15T00:00:00.000Z", "balanceCloseDate": "2026-11-08T00:00:00.000Z"},
        },
    ]
}

FATURAS = {
    "page": 1,
    "totalPages": 1,
    "results": [
        {"id": "fat-out", "dueDate": "2026-10-15T00:00:00.000Z", "billClosingDate": "2026-10-08T00:00:00.000Z", "totalAmount": 450.9},
    ],
}


def tx(id, data, descricao, valor, tipo="DEBIT", **extra):
    return {"id": id, "date": f"{data}T12:00:00.000Z", "description": descricao, "amount": valor, "type": tipo, "status": "POSTED", **extra}


TRANSACOES_CARTAO = [
    tx("t1", "2026-09-20", "Supermercado Bom Preço", 200.5, category="Groceries", creditCardMetadata={"billId": "fat-out"}),
    tx(
        "t2",
        "2026-09-25",
        "Loja de Sapatos 03/10",
        100,
        creditCardMetadata={"billId": "fat-out", "installmentNumber": 3, "totalInstallments": 10},
    ),
    tx("t3", "2026-09-28", "IOF compra internacional", 150.4, creditCardMetadata={"billId": "fat-out"}),
    tx("t4", "2026-09-30", "Pagamento recebido", -800, tipo="CREDIT", creditCardMetadata={"billId": "fat-out"}),
    tx("t5", "2026-10-20", "Padaria do Zé", 30, status="PENDING"),
]

TRANSACOES_CONTA = [
    tx("m1", "2026-11-01", "Pix enviado", 85.9, paymentData={"receiver": {"name": "Maria Exemplo"}, "paymentMethod": "PIX"}),
    tx("m2", "2026-11-03", "Pix recebido", 1000, tipo="CREDIT", paymentData={"payer": {"name": "Empresa X"}}),
    tx("m3", "2026-11-05", "Agendamento boleto", 50, status="PENDING"),
]


def api_falsa(caminho, **params):
    if caminho == "/accounts":
        return CONTAS
    if caminho.startswith("/items/"):
        # Com o MeuPluggy o conector é sempre ele, não o banco.
        return {"id": caminho.split("/")[-1], "connector": {"name": "MeuPluggy"}}
    if caminho == "/bills":
        return FATURAS
    if caminho == "/v2/transactions":
        lista = TRANSACOES_CARTAO if params["accountId"] == "cartao-1" else TRANSACOES_CONTA
        return {"results": [t for t in lista if params["dateFrom"] <= t["date"][:10] <= params["dateTo"]], "next": None}
    raise AssertionError(caminho)


class ConversaoTests(APITestCase):
    def test_item_da_fatura_tira_a_parcela_da_descricao_e_ignora_pagamento(self):
        i = conversao.item_da_fatura(TRANSACOES_CARTAO[1])
        self.assertEqual((i.descricao, i.valor, i.parcela_atual, i.parcela_total), ("Loja de Sapatos", 10_000, 3, 10))
        self.assertIsNone(conversao.item_da_fatura(TRANSACOES_CARTAO[3]))
        self.assertEqual(conversao.item_da_fatura(TRANSACOES_CARTAO[0]).categoria, "supermercado")

    def test_movimento_usa_o_nome_de_quem_recebeu_e_o_sinal_do_tipo(self):
        m = conversao.movimento(TRANSACOES_CONTA[0])
        self.assertEqual((m.descricao, m.origem, m.valor, m.documento), ("Maria Exemplo", "Pix enviado", -8_590, "m1"))
        self.assertEqual(conversao.movimento(TRANSACOES_CONTA[1]).valor, 100_000)

    def test_extrato_deixa_pendentes_de_fora(self):
        self.assertEqual(len(conversao.extrato("BB", TRANSACOES_CONTA).itens), 2)

    def test_centavos_sem_erro_de_ponto_flutuante(self):
        self.assertEqual(pluggy.centavos(0.1 + 0.2), 30)
        self.assertEqual(pluggy.centavos(-1520.35), -152_035)


class DesligadoTests(APITestCase):
    def setUp(self):
        self.usuario = Usuario.objects.create_user(email="eu@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(self.usuario)

    def test_sem_credenciais_o_modulo_some(self):
        r = self.client.get("/api/openfinance/")
        self.assertEqual(r.json(), {"ativo": False, "contas": []})
        self.assertEqual(self.client.post("/api/openfinance/extrato/", {}, format="json").status_code, 403)

    @override_settings(**LIGADO)
    def test_outro_usuario_da_instancia_nao_ve_as_contas(self):
        outro = Usuario.objects.create_user(email="outro@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(outro)
        self.assertEqual(self.client.get("/api/openfinance/").json()["ativo"], False)
        self.assertEqual(self.client.get("/api/openfinance/faturas/?pluggy=cartao-1").status_code, 403)


@override_settings(**LIGADO)
@patch("openfinance.pluggy._get", side_effect=api_falsa)
class LigadoTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.usuario = Usuario.objects.create_user(email="Eu@Exemplo.com", password="senha-forte-123", nome="Eu Exemplo")
        criar_categorias_padrao(self.usuario)
        self.client.force_authenticate(self.usuario)
        self.conta = Conta.objects.create(dono=self.usuario, nome="BB")
        self.cartao = Cartao.objects.create(dono=self.usuario, nome="Nubank", final="5555", limite=500_000, dia_fechamento=8, dia_vencimento=15)

    def test_estado_lista_as_contas(self, _):
        r = self.client.get("/api/openfinance/").json()
        self.assertTrue(r["ativo"])
        self.assertEqual([(c["id"], c["tipo"], c["saldo"]) for c in r["contas"]], [("cc-1", "BANK", 152_035), ("cartao-1", "CREDIT", 30_000)])

    def test_fatura_fechada_vira_previa_e_confirma_pela_rota_de_sempre(self, _):
        faturas = self.client.get("/api/openfinance/faturas/?pluggy=cartao-1").json()
        self.assertEqual(faturas, [{"id": "fat-out", "vence": "2026-10-15", "total": 45_090}])

        r = self.client.post("/api/openfinance/fatura/", {"cartao": self.cartao.id, "pluggy": "cartao-1", "fatura": "fat-out"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        p = r.json()
        self.assertEqual(p["ciclo"]["fecha"], "2026-10-08")
        self.assertEqual(p["total_lido"], 45_090)
        self.assertTrue(p["conferida"])
        self.assertTrue(p["final_confere"])
        # Pagamento da fatura anterior fica de fora; a compra da fatura aberta também.
        self.assertEqual([i["descricao"] for i in p["itens"]], ["Supermercado Bom Preço", "Loja de Sapatos", "IOF compra internacional"])
        mercado = Categoria.objects.get(dono=self.usuario, nome="Alimentação")
        self.assertEqual(p["itens"][0]["categoria"], mercado.id)
        self.assertEqual(Vinculo.objects.get(cartao=self.cartao).pluggy_conta, "cartao-1")

        r = self.client.post("/api/importar/fatura/confirmar/", {"cartao": self.cartao.id, "fecha": p["ciclo"]["fecha"], "itens": p["itens"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        # 2 únicas + parcela 3 e as 7 seguintes.
        self.assertEqual(Lancamento.objects.filter(cartao=self.cartao).count(), 10)

    def test_fatura_aberta(self, _):
        with patch("openfinance.views.date") as d:
            d.today.return_value = date(2026, 10, 25)
            d.fromisoformat = date.fromisoformat
            r = self.client.post("/api/openfinance/fatura/", {"cartao": self.cartao.id, "pluggy": "cartao-1"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([i["descricao"] for i in r.json()["itens"]], ["Padaria do Zé"])

    def test_extrato_vira_previa_e_nao_duplica(self, _):
        corpo = {"conta": self.conta.id, "pluggy": "cc-1", "desde": "2026-11-01", "ate": "2026-11-10"}
        p = self.client.post("/api/openfinance/extrato/", corpo, format="json").json()
        self.assertEqual([(i["descricao"], i["valor"], i["natureza"]) for i in p["itens"]], [("Maria Exemplo", 8_590, "despesa"), ("Empresa X", 100_000, "receita")])
        r = self.client.post("/api/importar/extrato/confirmar/", {"conta": self.conta.id, "itens": p["itens"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Lancamento.objects.filter(conta=self.conta).count(), 2)
        # Buscar de novo: as mesmas linhas vêm desmarcadas como já importadas.
        p = self.client.post("/api/openfinance/extrato/", corpo, format="json").json()
        self.assertEqual([i["importar"] for i in p["itens"]], [False, False])

    def test_tipo_de_conta_errado(self, _):
        r = self.client.post("/api/openfinance/extrato/", {"conta": self.conta.id, "pluggy": "cartao-1", "desde": "2026-11-01"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_cartao_de_outro_usuario(self, _):
        outro = Usuario.objects.create_user(email="x@exemplo.com", password="senha-forte-123")
        alheio = Cartao.objects.create(dono=outro, nome="X", limite=1, dia_fechamento=8, dia_vencimento=15)
        r = self.client.post("/api/openfinance/fatura/", {"cartao": alheio.id, "pluggy": "cartao-1"}, format="json")
        self.assertEqual(r.status_code, 400)


@override_settings(**LIGADO)
@patch("openfinance.pluggy._get", side_effect=api_falsa)
class TrazerContasTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.usuario = Usuario.objects.create_user(email="eu@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(self.usuario)

    def test_cria_conta_e_cartao_e_nao_repete(self, _):
        r = self.client.post("/api/openfinance/trazer-contas/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"contas": ["Nubank"], "cartoes": ["Nubank Platinum 5555"], "renomeadas": [], "conferir_datas": []})
        conta = Conta.objects.get(dono=self.usuario)
        self.assertEqual((conta.saldo_inicial, conta.tipo), (152_035, "corrente"))
        cartao = Cartao.objects.get(dono=self.usuario)
        self.assertEqual((cartao.final, cartao.limite, cartao.dia_fechamento, cartao.dia_vencimento), ("5555", 500_000, 8, 15))
        self.assertEqual(Vinculo.objects.get(conta=conta).pluggy_conta, "cc-1")
        # O estado já mostra cada conta da Pluggy ligada à do app.
        estado = self.client.get("/api/openfinance/").json()["contas"]
        self.assertEqual([(c["conta"], c["cartao"]) for c in estado], [(conta.id, None), (None, cartao.id)])

        r = self.client.post("/api/openfinance/trazer-contas/")
        self.assertEqual(r.json(), {"contas": [], "cartoes": [], "renomeadas": [], "conferir_datas": []})
        self.assertEqual(Conta.objects.filter(dono=self.usuario).count(), 1)

    def test_conta_ja_ligada_a_mao_nao_duplica(self, _):
        conta = Conta.objects.create(dono=self.usuario, nome="Minha conta")
        Vinculo.objects.create(dono=self.usuario, conta=conta, pluggy_conta="cc-1")
        self.assertEqual(self.client.post("/api/openfinance/trazer-contas/").json()["contas"], [])

    def test_renomeia_o_que_veio_com_o_nome_cru(self, _):
        cartao = Cartao.objects.create(dono=self.usuario, nome="platinum", limite=1, dia_fechamento=8, dia_vencimento=15)
        Vinculo.objects.create(dono=self.usuario, cartao=cartao, pluggy_conta="cartao-1")
        renomeado = Conta.objects.create(dono=self.usuario, nome="Minha conta")
        Vinculo.objects.create(dono=self.usuario, conta=renomeado, pluggy_conta="cc-1")
        self.client.post("/api/openfinance/trazer-contas/")
        cartao.refresh_from_db()
        renomeado.refresh_from_db()
        self.assertEqual((cartao.nome, renomeado.nome), ("Nubank Platinum", "Minha conta"))

    def test_outro_usuario_nao_pode(self, _):
        outro = Usuario.objects.create_user(email="outro@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(outro)
        self.assertEqual(self.client.post("/api/openfinance/trazer-contas/").status_code, 403)


class NomeDoBancoTests(APITestCase):
    def test_banco_pelo_numero_de_transferencia_e_pelo_nome(self):
        self.assertEqual(pluggy._banco_do_numero("0341/0001/12345-6"), "Itaú")
        self.assertEqual(pluggy._banco_no_texto("ITAÚ UNIBANCO S.A."), "Itaú")
        self.assertEqual(pluggy._banco_no_texto("platinum"), "")

    def test_nome_com_banco(self):
        C = pluggy.ContaPluggy
        self.assertEqual(pluggy.nome_com_banco(C("1", "BANK", "Banco Inter S.A.", "", 0, subtipo="SAVINGS_ACCOUNT", banco="Inter"), "Conta"), "Inter Poupança")
        self.assertEqual(pluggy.nome_com_banco(C("2", "CREDIT", "Black", "", 0, banco="Itaú"), "Cartão"), "Itaú Black")
        self.assertEqual(pluggy.nome_com_banco(C("3", "CREDIT", "Nubank Ultravioleta", "", 0, banco="Nubank"), "Cartão"), "Nubank Ultravioleta")
        # Sem conta corrente no item, a bandeira identifica o cartão.
        self.assertEqual(pluggy.nome_com_banco(C("4", "CREDIT", "platinum", "", 0, banco="Mastercard"), "Cartão"), "Mastercard Platinum")


# Como vieram as contas reais: BB com três contas de mesmo nome e cartões sem datas; Itaú com fatura.
CONTAS_REAIS = {
    "item-bb": [
        {"id": "bb1", "type": "BANK", "subtype": "CHECKING_ACCOUNT", "name": "BANCO DO BRASIL S/A", "number": "12345-6", "balance": 10,
         "bankData": {"transferNumber": "001/1234/12345-6"}},
        {"id": "bb2", "type": "BANK", "subtype": "CHECKING_ACCOUNT", "name": "BANCO DO BRASIL S/A", "number": "98765-4", "balance": 0},
        {"id": "bb3", "type": "BANK", "subtype": "SAVINGS_ACCOUNT", "name": "BANCO DO BRASIL S/A", "number": "555-1", "balance": 0},
        {"id": "bbc1", "type": "CREDIT", "subtype": "CREDIT_CARD", "name": "OUROCARD PLATINUM VISA", "number": "5085", "balance": 0, "creditData": {}},
        {"id": "bbc2", "type": "CREDIT", "subtype": "CREDIT_CARD", "name": "OUROCARD PLATINUM VISA", "number": "0099", "balance": 0, "creditData": {}},
    ],
    "item-itau": [
        {"id": "it1", "type": "BANK", "subtype": "CHECKING_ACCOUNT", "name": "Itau", "number": "1", "balance": 0},
        {"id": "itc1", "type": "CREDIT", "subtype": "CREDIT_CARD", "name": "AZUL ITAU VISA INFINITE", "number": "4321", "balance": 0, "creditData": {}},
    ],
}


def api_real(caminho, **params):
    if caminho == "/accounts":
        return {"results": CONTAS_REAIS[params["itemId"]]}
    if caminho.startswith("/items/"):
        return {"connector": {"name": "MeuPluggy"}}
    if caminho == "/bills":
        faturas = {"itc1": [{"id": "f1", "dueDate": "2026-11-03T00:00:00Z", "billClosingDate": "2026-10-24T00:00:00Z"}]}
        return {"results": faturas.get(params["accountId"], []), "totalPages": 1}
    raise AssertionError(caminho)


@override_settings(**{**LIGADO, "PLUGGY_ITEM_IDS": ["item-bb", "item-itau"]})
@patch("openfinance.pluggy._get", side_effect=api_real)
class ContasReaisTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.usuario = Usuario.objects.create_user(email="eu@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(self.usuario)

    def test_nomes_e_datas(self, _):
        r = self.client.post("/api/openfinance/trazer-contas/").json()
        self.assertEqual(r["contas"], ["Banco do Brasil 12345-6", "Banco do Brasil 98765-4", "Banco do Brasil Poupança", "Itaú"])
        self.assertEqual(r["cartoes"], ["Banco do Brasil Ourocard Platinum Visa 5085", "Banco do Brasil Ourocard Platinum Visa 0099", "Itaú Azul Visa Infinite 4321"])
        # O Itaú tirou as datas da última fatura; o BB não informou nenhuma: não inventa, pede para conferir.
        azul = Cartao.objects.get(final="4321")
        self.assertEqual((azul.dia_fechamento, azul.dia_vencimento), (24, 3))
        self.assertEqual(len(r["conferir_datas"]), 2)
        estado = {c["id"]: c for c in self.client.get("/api/openfinance/").json()["contas"]}
        self.assertTrue(estado["bbc1"]["conferir_datas"])
        self.assertFalse(estado["itc1"]["conferir_datas"])

        ouro = Cartao.objects.get(final="5085")
        resp = self.client.post("/api/openfinance/datas-conferidas/", {"cartao": ouro.id, "dia_fechamento": 5, "dia_vencimento": 12}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        ouro.refresh_from_db()
        self.assertEqual((ouro.dia_fechamento, ouro.dia_vencimento), (5, 12))
        self.assertFalse(Vinculo.objects.get(cartao=ouro).conferir_datas)

    def test_melhora_o_que_a_versao_anterior_criou(self, _):
        # Como ficou na versão anterior: nome cru ou banco repetido, dias inventados, sem nome_dado.
        conta = Conta.objects.create(dono=self.usuario, nome="Itaú Itau")
        Vinculo.objects.create(dono=self.usuario, conta=conta, pluggy_conta="it1")
        bb = Conta.objects.create(dono=self.usuario, nome="BANCO DO BRASIL S/A")
        Vinculo.objects.create(dono=self.usuario, conta=bb, pluggy_conta="bb1")
        azul = Cartao.objects.create(dono=self.usuario, nome="Itaú AZUL ITAU VISA INFINITE", limite=1, dia_fechamento=3, dia_vencimento=10)
        Vinculo.objects.create(dono=self.usuario, cartao=azul, pluggy_conta="itc1")
        ouro = Cartao.objects.create(dono=self.usuario, nome="Banco do Brasil OUROCARD PLATINUM VISA", limite=1, dia_fechamento=3, dia_vencimento=10)
        Vinculo.objects.create(dono=self.usuario, cartao=ouro, pluggy_conta="bbc1")

        r = self.client.post("/api/openfinance/trazer-contas/").json()
        for obj in (conta, bb, azul, ouro):
            obj.refresh_from_db()
        self.assertEqual((conta.nome, bb.nome), ("Itaú", "Banco do Brasil 12345-6"))
        self.assertEqual((azul.nome, azul.final, azul.dia_fechamento, azul.dia_vencimento), ("Itaú Azul Visa Infinite", "4321", 24, 3))
        self.assertEqual((ouro.nome, ouro.final), ("Banco do Brasil Ourocard Platinum Visa", "5085"))
        self.assertTrue(Vinculo.objects.get(cartao=ouro).conferir_datas)
        self.assertEqual(len(r["renomeadas"]), 4)
        # Renomeado pelo usuário depois: fica.
        conta.nome = "Conta salário"
        conta.save()
        self.client.post("/api/openfinance/trazer-contas/")
        conta.refresh_from_db()
        self.assertEqual(conta.nome, "Conta salário")


@override_settings(**LIGADO)
@patch("openfinance.pluggy._get", side_effect=api_falsa)
class ImportarRecentesTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.usuario = Usuario.objects.create_user(email="eu@exemplo.com", password="senha-forte-123")
        criar_categorias_padrao(self.usuario)
        self.client.force_authenticate(self.usuario)
        with patch("openfinance.pluggy._get", side_effect=api_falsa):
            self.client.post("/api/openfinance/trazer-contas/")
        self.conta = Conta.objects.get(dono=self.usuario)
        self.cartao = Cartao.objects.get(dono=self.usuario)

    def importar(self):
        import sys

        modulo = sys.modules[__name__]
        pagamento = tx("m4", "2026-11-06", "Pagamento de fatura", 450.9)
        with patch.object(modulo, "TRANSACOES_CONTA", TRANSACOES_CONTA + [pagamento]), patch("openfinance.views.date") as d, patch(
            # A importação decide pela data de hoje se a fatura ainda está aberta: sem isto, o
            # resultado muda conforme o dia em que a suíte roda.
            "importacao.servicos.date", wraps=date
        ) as d_importacao:
            d.today.return_value = date(2026, 11, 12)
            d.fromisoformat = date.fromisoformat
            d_importacao.today.return_value = date(2026, 11, 12)
            return self.client.post("/api/openfinance/importar-recentes/", {"dias": 60}, format="json")

    def test_cartao_fica_no_cartao_e_conta_vira_lancamento(self, _):
        r = self.importar()
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["pulados"], [])
        # Fatura de outubro: 2 únicas + parcela 3/10 e as 7 previstas; a padaria, ainda sem fatura no
        # banco, vai para a aberta.
        self.assertEqual(Lancamento.objects.filter(cartao=self.cartao).count(), 11)
        self.assertTrue(Lancamento.objects.filter(cartao=self.cartao, descricao="Padaria do Zé").exists())
        em_conta = Lancamento.objects.filter(conta=self.conta).order_by("data")
        self.assertEqual([(l.descricao, l.natureza) for l in em_conta], [("Maria Exemplo", "despesa"), ("Empresa X", "receita")])
        # O pagamento da fatura marca a fatura como paga, não vira despesa (seria contar duas vezes).
        from financas.models import PagamentoFatura

        self.assertTrue(PagamentoFatura.objects.filter(cartao=self.cartao, valor=45_090).exists())
        # O saldo de hoje continua o do banco.
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.saldo_inicial + 100_000 - 8_590 - 45_090, 152_035)

        # De novo: nada duplica.
        self.importar()
        self.assertEqual(Lancamento.objects.filter(conta=self.conta).count(), 2)
        self.assertEqual(Lancamento.objects.filter(cartao=self.cartao).count(), 11)
        saldo = self.conta.saldo_inicial
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.saldo_inicial, saldo)

    def test_importar_de_novo_corrige_o_que_estava_no_lugar_errado(self, _):
        self.importar()
        # Uma versão anterior deixou uma parcela prevista a mais na fatura aberta; a feita à mão fica.
        Lancamento.objects.create(dono=self.usuario, cartao=self.cartao, descricao="Parcela fantasma", valor=10_000, data=date(2026, 11, 7),
                                  natureza="despesa", importado=True, chave="x", parcela_atual=2, parcela_total=3, tipo="parcelada")
        Lancamento.objects.create(dono=self.usuario, cartao=self.cartao, descricao="Feita à mão", valor=5_000, data=date(2026, 11, 7), natureza="despesa")
        self.importar()
        self.assertFalse(Lancamento.objects.filter(descricao="Parcela fantasma").exists())
        self.assertEqual(Lancamento.objects.filter(cartao=self.cartao).count(), 12)

    def test_cartao_sem_datas_fica_de_fora(self, _):
        Vinculo.objects.filter(cartao=self.cartao).update(conferir_datas=True)
        r = self.importar().json()
        self.assertEqual(Lancamento.objects.filter(cartao=self.cartao).count(), 0)
        self.assertEqual(len(r["pulados"]), 1)


@override_settings(**{**LIGADO, "PLUGGY_ITEM_IDS": ["item-bb", "item-itau"]})
@patch("openfinance.pluggy._get", side_effect=api_real)
class CartaoDesativadoTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.usuario = Usuario.objects.create_user(email="eu@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(self.usuario)

    def test_desativado_nao_volta_nem_pede_datas(self, _):
        self.client.post("/api/openfinance/trazer-contas/")
        ouro = Cartao.objects.get(final="5085")
        r = self.client.patch(f"/api/cartoes/{ouro.id}/", {"ativo": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        ouro.refresh_from_db()
        self.assertFalse(ouro.ativo)
        ouro.nome = "BANCO DO BRASIL S/A"  # se fosse ativo, seria renomeado
        ouro.save()

        r = self.client.post("/api/openfinance/trazer-contas/").json()
        self.assertEqual((r["cartoes"], r["renomeadas"]), ([], []))
        self.assertEqual(Cartao.objects.filter(dono=self.usuario).count(), 3)
        estado = {c["id"]: c for c in self.client.get("/api/openfinance/").json()["contas"]}
        self.assertFalse(estado["bbc1"]["conferir_datas"])
        self.assertTrue(estado["bbc2"]["conferir_datas"])

        # Reativar é o mesmo PATCH.
        self.client.patch(f"/api/cartoes/{ouro.id}/", {"ativo": True}, format="json")
        self.assertTrue(self.client.get("/api/openfinance/").json()["contas"][3]["conferir_datas"])


class ParcelasNaFaturaAbertaTests(APITestCase):
    def test_a_proxima_parcela_de_cada_compra_entra_mesmo_com_data_fora_do_ciclo(self):
        meta = lambda k, n, fat=None: {"installmentNumber": k, "totalInstallments": n, "purchaseDate": "2026-06-02", **({"billId": fat} if fat else {})}
        transacoes = [
            tx("a3", "2026-10-02", "TV 3/10", 100, creditCardMetadata=meta(3, 10, "fat-out")),
            # Sem fatura: a 4/10 (data projetada em dezembro, fora do ciclo aberto) e as seguintes.
            tx("a4", "2026-12-02", "TV 4/10", 100, status="PENDING", creditCardMetadata=meta(4, 10)),
            tx("a5", "2027-01-02", "TV 5/10", 100, status="PENDING", creditCardMetadata=meta(5, 10)),
            tx("n1", "2026-11-20", "Mercado", 50, creditCardMetadata={}),
            tx("n0", "2026-10-05", "Já na fatura", 10, creditCardMetadata={"billId": "fat-out"}),
        ]
        transacoes.append(tx("n2", "2026-09-30", "Compra antes do ciclo", 20, creditCardMetadata={}))
        transacoes.append(tx("e1", "2026-11-21", "Estorno", -6.5, tipo="CREDIT", creditCardMetadata={}))
        lida = conversao.fatura_aberta("Nubank", "", {"fat-out"}, date(2026, 10, 9), date(2026, 12, 8), date(2026, 12, 15), transacoes)
        self.assertEqual(
            sorted((i.descricao, i.parcela_atual, i.valor) for i in lida.itens),
            [("Compra antes do ciclo", None, 2_000), ("Estorno", None, -650), ("Mercado", None, 5_000), ("TV", 4, 10_000)],
        )


class TotalDoBancoTests(APITestCase):
    def test_diferenca_para_o_total_do_banco_vira_linha(self):
        fatura = {"id": "f", "dueDate": "2026-10-15T00:00:00Z", "billClosingDate": "2026-10-08T00:00:00Z", "totalAmount": 500.9}
        lida = conversao.fatura_fechada("Nubank", "", [fatura], fatura, TRANSACOES_CARTAO[:3] and [
            {**t, "creditCardMetadata": {**t["creditCardMetadata"], "billId": "f"}} for t in TRANSACOES_CARTAO[:3]
        ])
        self.assertEqual(lida.itens[-1].valor, 5_000)
        self.assertIn("Juros", lida.itens[-1].descricao)
        self.assertTrue(lida.conferida)

    def test_aberta_preve_o_encargo_da_fatura_passada(self):
        fatura = {"id": "f", "dueDate": "2026-10-15T00:00:00Z", "billClosingDate": "2026-10-08T00:00:00Z", "totalAmount": 500.9}
        transacoes = [{**t, "creditCardMetadata": {**t["creditCardMetadata"], "billId": "f"}} for t in TRANSACOES_CARTAO[:3]]
        lida = conversao.fatura_aberta("Nubank", "", {"f"}, date(2026, 10, 9), date(2026, 11, 8), date(2026, 11, 15), transacoes, [fatura])
        self.assertEqual([(i.descricao[:8], i.valor) for i in lida.itens], [("Previsto", 5_000)])

    def test_proxima_parcela_no_dia_do_fechamento_fica_para_a_seguinte(self):
        def parcela(desc, valor, k, data):
            return {"id": f"{desc}{k}", "description": desc, "amount": valor, "date": data, "status": "POSTED",
                    "creditCardMetadata": {"installmentNumber": k, "totalInstallments": 10, "billId": None}}
        transacoes = [
            {"id": "x", "description": "Antiga", "amount": 10, "date": "2026-11-01", "creditCardMetadata": {"billId": "f"}},
            parcela("FEHEROSSH", 106.31, 1, "2026-11-20"),
            parcela("FEHEROSSH LTDA", 106.33, 2, "2026-12-05"),
            parcela("OUTRA LOJA", 106.31, 2, "2026-12-05"),
        ]
        lida = conversao.fatura_aberta("MP", "", {"f"}, date(2026, 11, 6), date(2026, 12, 5), date(2026, 12, 10), transacoes)
        self.assertEqual(sorted((i.descricao, i.parcela_atual) for i in lida.itens), [("FEHEROSSH", 1), ("OUTRA LOJA", 2)])

    def test_credito_pendente_nao_abate_a_fatura_aberta(self):
        transacoes = [
            {"id": "x", "description": "Antiga", "amount": 10, "date": "2026-11-01", "creditCardMetadata": {"billId": "f"}},
            {"id": "a", "description": "Mercado", "amount": 100, "date": "2026-11-10", "status": "POSTED", "creditCardMetadata": {}},
            {"id": "b", "description": "Reducao mensalidade", "amount": -52.5, "date": "2026-11-11", "status": "PENDING", "creditCardMetadata": {}},
            {"id": "c", "description": "Estorno loja", "amount": -20, "date": "2026-11-12", "status": "POSTED", "creditCardMetadata": {}},
        ]
        lida = conversao.fatura_aberta("Itau", "", {"f"}, date(2026, 10, 24), date(2026, 11, 23), date(2026, 12, 1), transacoes)
        self.assertEqual(sorted(i.valor for i in lida.itens), [-2_000, 10_000])


class FechamentoDeCadaFaturaTests(APITestCase):
    """O Itaú fecha no 23, 24 ou 25 conforme o mês: cada fatura do app usa o dia que o banco informou."""

    def test_fatura_fechada_usa_o_dia_do_banco(self):
        from financas.models import PagamentoFatura
        from financas.servicos import fatura_aberta, fatura_que_fecha_em
        from openfinance.views import registrar_fechamentos

        u = get_user_model().objects.create_user(email="i@exemplo.com", password="senha-forte-123")
        cartao = Cartao.objects.create(dono=u, nome="Itaú Azul", limite=1_000_000, dia_fechamento=23, dia_vencimento=1)
        PagamentoFatura.objects.create(dono=u, cartao=cartao, fecha=date(2026, 10, 23), valor=100, data=date(2026, 11, 1))
        registrar_fechamentos(cartao, [{"id": "a", "dueDate": "2026-11-01", "billClosingDate": "2026-10-25T00:00:00Z"},
                                       {"id": "b", "dueDate": "2026-10-01", "billClosingDate": "2026-09-24T00:00:00Z"}])
        cartao.refresh_from_db()
        self.assertEqual(cartao.fechamentos, {"2026-10": 25, "2026-09": 24})
        self.assertEqual(cartao.vencimentos, {"2026-10": "2026-11-01", "2026-09": "2026-10-01"})
        outubro = fatura_que_fecha_em(cartao, date(2026, 10, 25))
        self.assertEqual((outubro.abre, outubro.fecha), (date(2026, 9, 25), date(2026, 10, 25)))
        self.assertEqual(outubro.vence, date(2026, 11, 1))
        # A aberta começa no dia seguinte ao fechamento real e fecha no dia de costume.
        aberta = fatura_aberta(cartao, date(2026, 11, 18))
        self.assertEqual((aberta.abre, aberta.fecha), (date(2026, 10, 26), date(2026, 11, 23)))
        # O pagamento registrado foi junto para o novo dia.
        self.assertTrue(PagamentoFatura.objects.filter(cartao=cartao, fecha=date(2026, 10, 25)).exists())


EMPRESTIMOS = {
    "results": [
        {
            "id": "emp-1",
            "contractNumber": "000123456789",
            "productName": "CREDITO PESSOAL",
            "contractDate": "2026-01-10",
            "contractAmount": 12000.00,
            "firstInstallmentDueDate": "2026-02-05",
            "dueDate": "2027-01-05",
            "interestRates": [{"preFixedRate": 0.0189, "taxPeriodicity": "AM"}],
            "installments": {"totalNumberOfInstallments": 12, "paidInstallments": 3, "dueInstallments": 9},
            "payments": {
                "contractOutstandingBalance": 8500.00,
                "releases": [{"paidDate": "2026-04-05", "paidAmount": 1100.00, "isOverParcelPayment": False}],
            },
        },
        {"id": "emp-2", "productName": "CDC", "contractAmount": 500, "payments": {"contractOutstandingBalance": 0}},
    ],
    "totalPages": 1,
}


def api_com_emprestimos(caminho, **params):
    if caminho == "/loans":
        return EMPRESTIMOS
    return api_falsa(caminho, **params)


@override_settings(**LIGADO)
@patch("openfinance.pluggy._get", side_effect=api_com_emprestimos)
class TrazerEmprestimosTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.usuario = Usuario.objects.create_user(email="eu@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(self.usuario)

    def test_traz_empréstimo_com_parcelas_pagas_e_nao_repete(self, _):
        from financas.models import Emprestimo

        r = self.client.post("/api/openfinance/trazer-emprestimos/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"novos": ["Credito Pessoal 456789"], "atualizados": [], "quitados": 1})
        e = Emprestimo.objects.get(dono=self.usuario)
        self.assertEqual((e.direcao, e.instituicao, e.parcela_valor, e.parcelas_total, e.dia_vencimento), ("devo", "Nubank", 110_000, 12, 5))
        self.assertEqual(e.valor_total, 110_000 * 12)
        self.assertEqual(str(e.juros_mensal), "1.890")
        self.assertEqual([p.data for p in e.pagamentos.order_by("data")], [date(2026, 2, 5), date(2026, 3, 5), date(2026, 4, 5)])
        # De novo: atualiza o mesmo, sem duplicar nem repetir pagamentos.
        r = self.client.post("/api/openfinance/trazer-emprestimos/")
        self.assertEqual(r.json()["atualizados"], ["Credito Pessoal 456789"])
        self.assertEqual(Emprestimo.objects.filter(dono=self.usuario).count(), 1)
        self.assertEqual(e.pagamentos.count(), 3)

    def test_so_o_dono_das_contas(self, _):
        outro = Usuario.objects.create_user(email="outro@exemplo.com", password="senha-forte-123")
        self.client.force_authenticate(outro)
        self.assertEqual(self.client.post("/api/openfinance/trazer-emprestimos/").status_code, 403)
