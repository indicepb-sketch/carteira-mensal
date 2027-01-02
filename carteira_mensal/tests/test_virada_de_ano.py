import pandas as pd

import atualizacao_diaria as ad
from calendario_b3 import last_trading_day


def test_ultimo_pregao_desconta_feriado_da_b3():
    assert last_trading_day(2026, 12) == pd.Timestamp("2026-12-30")   # 31/12 sem pregao
    assert last_trading_day(2026, 11) == pd.Timestamp("2026-11-30")
    assert last_trading_day(2027, 12) == pd.Timestamp("2027-12-30")
    assert ad.last_weekday_of("2026-12") == "2026-12-30"


def test_grafico_de_alocacao_aceita_arredondamento_acima_de_100():
    import relatorio_mensal as rm

    assert rm.chart_allocation(1.0000000000000002, max(0.0, 1.0 - 1.0000000000000002)) is not None
