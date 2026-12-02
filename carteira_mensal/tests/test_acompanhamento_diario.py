"""Grafico e tabela do acompanhamento diario (Moderado, Arrojado, IBOV e CDI)."""
import pandas as pd
import pytest

from app import streamlit_app_user as app


def _series(model):
    return pd.DataFrame({"data": pd.to_datetime(["2026-11-30", "2026-12-01", "2026-12-02"]), "retorno_modelo": [0.0, model, -model],
                         "retorno_ibov": [0.0, -0.02, 0.01], "retorno_cdi_liquido": [0.0, 0.0004, 0.0008], "cdi_estimado": [False, False, True]})


def test_chart_has_both_profiles_ibov_and_cdi_with_values_in_reais():
    fig = app.daily_chart({"moderado": _series(0.01), "arrojado": _series(0.02)}, 10_000.0)
    assert [trace.name for trace in fig.data] == ["Moderado", "Arrojado", "IBOV", "CDI liquido"]
    assert list(fig.data[0].x) == ["30/11", "01/12", "02/12"]
    assert fig.data[1].customdata[1] == app.money(10_200.0)


def test_table_shows_day_return_accumulated_and_reais_most_recent_first():
    table = app.daily_table(_series(0.10), 10_000.0)
    assert table["Data"].tolist() == ["02/12/2026", "01/12/2026", "30/11/2026"]
    assert table.iloc[0]["Acumulado"] == app.pct(-0.10) and table.iloc[0]["No dia"] == app.pct(0.90 / 1.10 - 1)
    assert table.iloc[0]["Valor"] == app.money(9_000.0) and table.iloc[0]["Ganho/perda"] == app.money(-1_000.0)
    assert table["CDI"].tolist() == ["estimado", "oficial", "oficial"]


def test_month_axis_has_every_session_and_leaves_future_days_blank():
    sessions = app.month_sessions("2026-12")
    labels = [d.strftime("%d/%m") for d in sessions]
    assert len(sessions) == 20 and not {"24/12", "25/12", "31/12"} & set(labels)          # sem pregao na B3
    fig = app.daily_chart({"moderado": _series(0.01)}, 10_000.0, "2026-12")
    x = list(fig.data[0].x)
    assert x[0] == "30/11" and x[1:] == labels and len(x) == 21
    y = list(fig.data[0].y)
    assert y[:3] == [0.0, 0.01, -0.01] and all(pd.isna(v) for v in y[3:])                 # futuro em branco, sem projecao
    assert fig.data[0].customdata[-1] == "-"


def test_a_session_with_data_is_never_dropped_even_if_listed_as_holiday():
    assert pd.Timestamp("2026-12-24") in app.month_sessions("2026-12", [pd.Timestamp("2026-12-24")])
