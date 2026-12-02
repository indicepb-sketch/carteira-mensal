"""CXSE3 (Caixa Seguridade) e acao: o nome com 'caixa' nao pode ser confundido com reserva/CDI."""
import pandas as pd

from portfolio_execution import executable_portfolio, is_cdi, practical_partial_return


def test_only_real_cash_lines_are_treated_as_cdi():
    assert not is_cdi(pd.Series({"ticker": "CXSE3.SA", "nome": "CAIXA SEGURI", "setor": "Previdencia e Seguros"}))
    assert is_cdi(pd.Series({"ticker": "CDI", "nome": "CDI / Tesouro Selic liquido", "setor": "Renda fixa"}))
    assert is_cdi(pd.Series({"ticker": "X", "nome": "Reserva/CDI liquido", "setor": "Protecao"}))


def test_caixa_seguridade_stays_in_the_executable_plan():
    frame = pd.DataFrame([
        {"ticker": "CXSE3.SA", "nome": "CAIXA SEGURI", "setor": "Previdencia e Seguros", "peso_recomendado": 0.5, "preco_entrada_fechamento_mes_anterior": 20.0, "nota_final": 80},
        {"ticker": "WEGE3.SA", "nome": "WEG", "setor": "Maquinas", "peso_recomendado": 0.5, "preco_entrada_fechamento_mes_anterior": 50.0, "nota_final": 80},
    ])
    plan, removed, totals = executable_portfolio(frame, 10000.0, 0.01, True)
    assert set(plan["ticker"]) == {"CXSE3.SA", "WEGE3.SA", "CDI"} and totals["stock_value"] > 9990.0


def test_partial_prices_replace_the_formation_price_instead_of_being_suffixed():
    executable = pd.DataFrame([{"ticker": "WEGE3.SA", "peso_executavel": 1.0, "preco_atual": 40.0}])          # preco da formacao
    assets = pd.DataFrame([{"ticker": "WEGE3.SA", "retorno_periodo": 0.10, "preco_entrada": 50.0, "preco_atual": 55.0}])
    result, detail = practical_partial_return(executable, assets, 0.0)
    assert result == 0.10 and detail["preco_atual"].tolist() == [55.0] and detail["preco_entrada"].tolist() == [50.0]
    assert not [c for c in detail.columns if c.endswith(("_x", "_y"))]
