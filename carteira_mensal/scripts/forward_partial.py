from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from portfolio_execution import executable_portfolio, practical_partial_return
from production_registry import load_active, load_methodology, load_month
import perfil as profiles

EXCEL_DIR = ROOT / "output" / "excel"
LOG_DIR = ROOT / "output" / "logs"
RAW_DIR = ROOT / "data" / "raw"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Calcula parcial do forward-test mensal.")
    parser.add_argument("--mes", required=True, help="Mes no formato YYYY-MM")
    parser.add_argument("--arquivo", default=None, help="Arquivo forward especifico opcional")
    parser.add_argument("--perfil", default="moderado", help="Perfil da carteira (moderado ou arrojado). Padrao: moderado.")
    parser.add_argument("--data-avaliacao", default=None, help="Data final da avaliacao no formato YYYY-MM-DD. Se omitida, usa a data atual.")
    parser.add_argument("--allow-network", action="store_true", help="Autoriza consulta ao yfinance com os tickers da carteira. Sem esta flag, usa apenas cache local para precos.")
    parser.add_argument("--cdi-auto", action="store_true", help="Busca CDI diario automaticamente no Banco Central/SGS e calcula retorno liquido de IR da parcela defensiva. Nao envia tickers.")
    return parser.parse_args()


def ir_rate_by_days(days: int) -> float:
    if days <= 180:
        return 0.225
    if days <= 360:
        return 0.20
    if days <= 720:
        return 0.175
    return 0.15


def fetch_cdi_gross_return(start: pd.Timestamp, end: pd.Timestamp) -> tuple[float, pd.DataFrame, str]:
    import json
    from urllib.parse import urlencode
    from urllib.request import urlopen

    start = start.normalize()
    end = end.normalize()
    url = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.12/dados"
    # Include recent published observations so an empty new-month range is not a 404.
    params = {
        "formato": "json",
        "dataInicial": (start - pd.Timedelta(days=10)).strftime("%d/%m/%Y"),
        "dataFinal": end.strftime("%d/%m/%Y"),
    }
    with urlopen(f"{url}?{urlencode(params)}", timeout=20) as response:
        rows = json.loads(response.read().decode("utf-8"))
    if not rows:
        return np.nan, pd.DataFrame(columns=["data", "cdi_diario_pct", "cdi_diario_decimal"]), "sem_dados_bcb_sgs_12"
    frame = pd.DataFrame(rows)
    frame["data"] = pd.to_datetime(frame["data"], dayfirst=True, errors="coerce")
    frame["cdi_diario_pct"] = pd.to_numeric(frame["valor"].astype(str).str.replace(",", ".", regex=False), errors="coerce")
    frame = frame.dropna(subset=["data", "cdi_diario_pct"])
    frame = frame.loc[frame["data"].between(start, end)].sort_values("data")
    frame["cdi_diario_decimal"] = frame["cdi_diario_pct"] / 100.0
    gross = float((1.0 + frame["cdi_diario_decimal"]).prod() - 1.0) if not frame.empty else np.nan
    return gross, frame[["data", "cdi_diario_pct", "cdi_diario_decimal"]], "bcb_sgs_12"


MAX_CDI_ESTIMATED_DAYS = 5


def extend_cdi_with_last_rate(cdi_daily: pd.DataFrame, trading_days: pd.DatetimeIndex, target: pd.Timestamp,
                              max_days: int = MAX_CDI_ESTIMATED_DAYS) -> tuple[pd.DataFrame, int]:
    """O CDI do BCB sai com defasagem de ~1 dia util; as cotacoes saem no mesmo dia.

    Para o parcial do mes em andamento, os pregoes ainda sem CDI oficial usam a ultima taxa diaria conhecida
    (o CDI so muda nas reunioes do Copom). Os dias estimados ficam marcados e sao substituidos pelo oficial
    na primeira atualizacao apos a publicacao. Acima de `max_days` pregoes de defasagem nao se estima nada.
    """
    official = cdi_daily.assign(estimado=False)
    last = official.sort_values("data").iloc[-1]
    end = pd.Timestamp(last["data"]).normalize()
    days = [d.normalize() for d in pd.DatetimeIndex(trading_days) if end < d.normalize() <= target.normalize()]
    if not days or len(days) > max_days:
        return official, 0
    extra = pd.DataFrame({"data": days, "cdi_diario_pct": float(last["cdi_diario_pct"]),
                          "cdi_diario_decimal": float(last["cdi_diario_decimal"]), "estimado": True})
    return pd.concat([official, extra], ignore_index=True), len(days)


def cdi_publication_pending(month: str, requested_date: pd.Timestamp, explicit_date: bool, local_today: date | None = None) -> bool:
    local_today = local_today or datetime.now(ZoneInfo("America/Fortaleza")).date()
    return (
        not explicit_date
        and month == local_today.strftime("%Y-%m")
        and requested_date.date() == local_today
        and len(pd.bdate_range(requested_date.replace(day=1), requested_date)) <= 3
    )


def cdi_net_return(gross_return: float | None, start: pd.Timestamp, end: pd.Timestamp) -> tuple[float, float, int]:
    days = max(int((end.normalize() - start.normalize()).days), 1)
    tax_rate = ir_rate_by_days(days)
    if gross_return is None or pd.isna(gross_return):
        return np.nan, tax_rate, days
    gross = float(gross_return)
    tax = max(gross, 0.0) * tax_rate
    return gross - tax, tax_rate, days


def parse_month(value: str) -> tuple[int, int, str]:
    match = re.fullmatch(r"(\d{4})-(\d{2})", value.strip())
    if not match:
        raise ValueError("--mes deve estar no formato YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    return year, month, f"{year:04d}-{month:02d}"


def latest_forward_file(year: int, month: int) -> Path:
    files = sorted(
        EXCEL_DIR.glob(f"carteira_forward_{year:04d}_{month:02d}*.xlsx"),
        key=lambda p: p.stat().st_mtime,
    )
    files = [p for p in files if not p.name.startswith("parcial_")]
    if not files:
        raise FileNotFoundError(f"carteira_forward_{year:04d}_{month:02d}*.xlsx nao encontrado")
    return files[-1]


def read_fields(path: Path, sheet: str) -> dict[str, Any]:
    try:
        frame = pd.read_excel(path, sheet_name=sheet)
    except ValueError:
        return {}
    if {"campo", "valor"}.issubset(frame.columns):
        return dict(zip(frame["campo"].astype(str), frame["valor"]))
    if {"metrica", "valor"}.issubset(frame.columns):
        return dict(zip(frame["metrica"].astype(str), frame["valor"]))
    return {}


def load_portfolio(path: Path) -> pd.DataFrame:
    try:
        frame = pd.read_excel(path, sheet_name="Carteira Aplicada")
    except ValueError:
        frame = pd.read_excel(path, sheet_name="Carteira Forward")
    if "ticker" not in frame or "peso_recomendado" not in frame:
        raise ValueError("Arquivo forward nao contem ticker/peso_recomendado")
    return frame.copy()


def download_prices(tickers: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    import yfinance as yf

    if not tickers:
        return pd.DataFrame()
    raw = yf.download(
        tickers=" ".join(tickers),
        start=(start - pd.Timedelta(days=5)).date(),
        end=(end + pd.Timedelta(days=1)).date(),
        auto_adjust=False,
        group_by="ticker",
        threads=False,
        progress=False,
    )
    out: dict[str, pd.Series] = {}
    for ticker in tickers:
        if isinstance(raw.columns, pd.MultiIndex):
            if (ticker, "Adj Close") in raw.columns:
                series = raw[(ticker, "Adj Close")]
            elif (ticker, "Close") in raw.columns:
                series = raw[(ticker, "Close")]
            else:
                series = pd.Series(dtype=float)
        else:
            col = "Adj Close" if "Adj Close" in raw.columns else "Close" if "Close" in raw.columns else None
            series = raw[col] if col else pd.Series(dtype=float)
        out[ticker] = pd.to_numeric(series, errors="coerce").dropna()
    return pd.DataFrame(out)



def load_local_price_series(ticker: str) -> pd.Series:
    safe = ticker.replace(".", "_")
    candidates = [
        RAW_DIR / f"prices_{safe}.csv",
        RAW_DIR / f"prices_{safe}_via_{safe}.csv",
    ]
    if ticker == "^BVSP":
        candidates = [RAW_DIR / "prices_^BVSP_via_BVSP.csv", RAW_DIR / "prices_^BVSP.csv"]
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            frame = pd.read_csv(candidate, skiprows=[1, 2])
        except Exception:
            continue
        date_col = "Price" if "Price" in frame.columns else "Date" if "Date" in frame.columns else frame.columns[0]
        value_col = "Adj Close" if "Adj Close" in frame.columns else "Close" if "Close" in frame.columns else None
        if value_col is None:
            continue
        dates = pd.to_datetime(frame[date_col], errors="coerce")
        values = pd.to_numeric(frame[value_col], errors="coerce")
        series = pd.Series(values.to_numpy(), index=dates).dropna()
        series = series[series.index.notna()].sort_index()
        if not series.empty:
            return series
    return pd.Series(dtype=float)


def add_local_benchmark(prices: pd.DataFrame) -> pd.DataFrame:
    if "^BVSP" in prices.columns:
        return prices
    ibov = load_local_price_series("^BVSP")
    if ibov.empty:
        return prices
    out = prices.copy()
    out["^BVSP"] = ibov
    return out

def cache_prices_from_old_partial(year: int, month: int) -> pd.DataFrame:
    path = EXCEL_DIR / f"parcial_carteira_forward_{year:04d}_{month:02d}.xlsx"
    if not path.exists():
        return pd.DataFrame()
    try:
        assets = pd.read_excel(path, sheet_name="Ativos")
    except Exception:
        return pd.DataFrame()
    if not {"ticker", "preco_atual", "data_atual"}.issubset(assets.columns):
        return pd.DataFrame()
    data_atual = pd.to_datetime(assets["data_atual"], errors="coerce").dropna()
    if data_atual.empty:
        return pd.DataFrame()
    date = data_atual.max().normalize()
    return pd.DataFrame(
        {
            str(row["ticker"]): pd.Series(
                [pd.to_numeric(row.get("preco_atual"), errors="coerce")],
                index=[date],
            )
            for _, row in assets.iterrows()
            if str(row.get("ticker", "")).upper() not in {"CAIXA", "CDI"}
        }
    )


def last_price(series: pd.Series, date: pd.Timestamp) -> tuple[float, pd.Timestamp | None]:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    clean = clean[clean.index <= date]
    if clean.empty:
        return np.nan, None
    return float(clean.iloc[-1]), pd.Timestamp(clean.index[-1]).normalize()


def return_from_single_adjusted_series(
    series: pd.Series,
    entry_date: pd.Timestamp,
    evaluation_date: pd.Timestamp,
) -> tuple[float, pd.Timestamp | None, float, pd.Timestamp | None, float]:
    """Calcula retorno usando a mesma serie ajustada nas duas pontas."""
    entry, entry_price_date = last_price(series, entry_date)
    current, current_price_date = last_price(series, evaluation_date)
    if pd.isna(entry) or pd.isna(current) or not entry:
        return entry, entry_price_date, current, current_price_date, np.nan
    return entry, entry_price_date, current, current_price_date, current / entry - 1.0


def require_price_on(series: pd.Series, date: pd.Timestamp, ticker: str) -> None:
    value, observed_date = last_price(series, date)
    if pd.isna(value) or observed_date != date:
        raise RuntimeError(f"Cotacao de {ticker} ausente em {date.date().isoformat()}; parcial nao publicada")


def build_daily_series(executable_assets: pd.DataFrame, prices: pd.DataFrame, cdi_daily: pd.DataFrame,
                       entry_date: pd.Timestamp, end_date: pd.Timestamp) -> pd.DataFrame:
    """Evolucao dia a dia da carteira executavel, do IBOV e do CDI liquido, acumulada desde a entrada.

    Usa a MESMA regra do retorno oficial (pesos executaveis, precos ajustados, saldo no CDI liquido de IR), de modo que o
    ultimo dia reproduz o numero oficial do parcial. A primeira linha e a data de entrada (tudo zero).
    """
    weights = executable_assets.set_index(executable_assets["ticker"].astype(str).str.upper())["peso_executavel"].astype(float)
    stocks = [t for t in weights.index if t != "CDI"]
    days = [d for d in prices["^BVSP"].dropna().index if entry_date < d <= end_date]
    ibov_entry, _ = last_price(prices["^BVSP"], entry_date)
    entry_prices = {t: last_price(prices[t], entry_date)[0] for t in stocks}
    rows = [{"data": entry_date, "retorno_modelo": 0.0, "retorno_ibov": 0.0, "retorno_cdi_liquido": 0.0, "cdi_estimado": False}]
    for day in days:
        period = cdi_daily.loc[cdi_daily["data"].le(day)]
        gross = float((1.0 + period["cdi_diario_decimal"]).prod() - 1.0)
        cdi_net = cdi_net_return(gross, entry_date, day)[0]
        model = float(weights.get("CDI", 0.0)) * cdi_net
        for ticker in stocks:
            model += float(weights[ticker]) * (last_price(prices[ticker], day)[0] / entry_prices[ticker] - 1.0)
        estimated = bool(period["estimado"].any()) if "estimado" in period else False
        rows.append({"data": day, "retorno_modelo": model, "retorno_ibov": last_price(prices["^BVSP"], day)[0] / ibov_entry - 1.0,
                     "retorno_cdi_liquido": cdi_net, "cdi_estimado": estimated})
    return pd.DataFrame(rows)


def main() -> None:
    args = parse_args()
    year, month, mes_key = parse_month(args.mes)
    global EXCEL_DIR
    perfil = profiles.normalize(getattr(args, "perfil", None))
    if perfil != profiles.DEFAULT_PROFILE:
        EXCEL_DIR = EXCEL_DIR / perfil                        # as funcoes abaixo leem e gravam na pasta do perfil (o Moderado usa a pasta de sempre)
    forward, manifest = load_active(ROOT) if perfil == profiles.DEFAULT_PROFILE else load_active(ROOT, perfil)
    closing_past_month = mes_key < manifest["month"]
    if mes_key > manifest["month"]:
        raise ValueError(f"Parcial oficial somente para o mes ativo ou anteriores: {manifest['month']}")
    if closing_past_month:
        # Mes ja encerrado: so e permitido o fechamento, com data de avaliacao explicita.
        forward, manifest = load_month(mes_key, ROOT) if perfil == profiles.DEFAULT_PROFILE else load_month(mes_key, ROOT, perfil)
        if not args.data_avaliacao:
            raise ValueError("Fechar mes anterior exige --data-avaliacao (ultimo dia util do mes)")
    if args.arquivo and (ROOT / args.arquivo).resolve() != forward.resolve():
        raise ValueError("Arquivo solicitado difere da carteira oficial ativa")
    execution = load_methodology(manifest["version"], ROOT)["execution"]
    if (execution["scenario"] != "TOP15" or execution["unallocated_to"] != "CDI"
            or float(execution["capital_reference"]) != 10000
            or int(execution["max_stocks"]) != 15
            or float(execution["min_weight_default"]) != .01
            or execution["fractional_default"] is not True):
        raise ValueError("Metodologia ativa nao possui a execucao esperada")
    if not args.allow_network:
        raise ValueError("Parcial oficial requer --allow-network; cache antigo nao e fonte oficial")
    if not args.cdi_auto:
        raise ValueError("Parcial oficial requer --cdi-auto para a reserva e a data de corte comum")

    portfolio = load_portfolio(forward)
    fields = read_fields(forward, "Resumo Forward")
    entry_date = pd.to_datetime(fields.get("data_limite_dados_selecao", fields.get("data_preco_entrada", ""))).normalize()
    if pd.isna(entry_date):
        entry_date = pd.to_datetime(portfolio.get("data_preco_entrada", pd.Series(dtype=str)).dropna().iloc[0]).normalize()
    requested_date = pd.to_datetime(args.data_avaliacao).normalize() if args.data_avaliacao else pd.Timestamp(datetime.now(ZoneInfo("America/Fortaleza")).date())
    if pd.isna(requested_date):
        raise ValueError("--data-avaliacao deve estar no formato YYYY-MM-DD")
    calendar_end = (pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)).normalize()
    last_weekday = pd.bdate_range(pd.Timestamp(year=year, month=month, day=1), calendar_end)[-1].normalize()
    defensive_tickers = {"CAIXA", "CDI"}
    tickers = [t for t in portfolio["ticker"].astype(str).str.upper().tolist() if t not in defensive_tickers]

    prices = download_prices(tickers + ["^BVSP"], entry_date, requested_date)
    source = "yfinance"
    if prices.empty:
        raise RuntimeError("Cotacoes indisponiveis; parcial oficial nao publicada")
    cdi_gross, cdi_daily, cdi_source = fetch_cdi_gross_return(entry_date + pd.Timedelta(days=1), requested_date)
    if cdi_daily.empty and not closing_past_month:
        # primeiros dias do mes: ainda nao ha CDI oficial do periodo; a ultima taxa publicada (antes da entrada) serve de base para a estimativa
        _, prior, prior_source = fetch_cdi_gross_return(entry_date - pd.Timedelta(days=10), entry_date)
        if not prior.empty:
            cdi_daily, cdi_source = prior, prior_source
    if cdi_daily.empty:
        if cdi_publication_pending(mes_key, requested_date, args.data_avaliacao is not None):
            print(f"CDI do periodo {mes_key} ainda nao publicado pelo BCB; parcial nao gerada. Nova tentativa no proximo agendamento.")
            return
        raise RuntimeError("CDI oficial indisponivel; parcial nao publicada")
    if not closing_past_month:       # fechamento de mes usa so CDI oficial; o parcial do mes aberto pode estimar os ultimos pregoes
        price_end = min(pd.Timestamp(prices[t].dropna().index.max()).normalize() for t in tickers + ["^BVSP"] if t in prices)
        cdi_daily, _ = extend_cdi_with_last_rate(cdi_daily, prices["^BVSP"].dropna().index, min(requested_date, price_end))
    else:
        cdi_daily = cdi_daily.assign(estimado=False)
    official_cdi_end = pd.Timestamp(cdi_daily.loc[~cdi_daily["estimado"], "data"].max()).normalize()
    cdi_daily = cdi_daily.loc[cdi_daily["data"].gt(entry_date)].copy()          # so os dias do periodo da carteira
    if cdi_daily.empty:
        print(f"Ainda nao ha pregao de {mes_key} apos a entrada; parcial nao gerada. Nova tentativa no proximo agendamento.")
        return
    estimated_days = int(cdi_daily.loc[cdi_daily["data"].le(requested_date), "estimado"].sum())
    today = min(requested_date, pd.Timestamp(cdi_daily["data"].max()).normalize())
    if today <= entry_date or today.month != month or today.year != year:
        raise RuntimeError("CDI ainda nao possui data util no mes da carteira")
    cdi_daily = cdi_daily.loc[cdi_daily["data"].le(today)].copy()
    cdi_gross = float((1.0 + cdi_daily["cdi_diario_decimal"]).prod() - 1.0)
    for ticker in tickers + ["^BVSP"]:
        if ticker not in prices:
            raise RuntimeError(f"Cotacao de {ticker} indisponivel; parcial nao publicada")
        require_price_on(prices[ticker], entry_date, ticker)
        require_price_on(prices[ticker], today, ticker)
    period_status = "fechamento_mes" if today >= last_weekday and not estimated_days else "parcial_mes_em_andamento"
    if closing_past_month and period_status != "fechamento_mes":
        print(f"Fechamento de {mes_key} adiado: dados comuns (cotacoes/CDI) so vao ate {today.date()}, ultimo dia util e {last_weekday.date()}.")
        return
    cdi_net, cdi_ir_rate, cdi_days = cdi_net_return(cdi_gross, entry_date, today)

    rows = []
    for _, row in portfolio.iterrows():
        ticker = str(row.get("ticker", "")).upper()
        weight = float(row.get("peso_recomendado", 0.0) or 0.0)
        if ticker in defensive_tickers:
            defensive_return = cdi_net
            rows.append(
                {
                    "ticker": "CDI",
                    "peso_recomendado": weight,
                    "preco_entrada": np.nan,
                    "preco_atual": np.nan,
                    "data_avaliacao": today.date().isoformat(),
                    "retorno_periodo": defensive_return,
                    "contribuicao": defensive_return * weight,
                    "fonte_preco": cdi_source,
                    "retorno_cdi_bruto_periodo": cdi_gross,
                    "aliquota_ir_cdi": cdi_ir_rate,
                    "dias_corridos_cdi": cdi_days,
                    "retorno_cdi_liquido_periodo": cdi_net,
                }
            )
            continue
        recommended_entry = row.get("preco_entrada_fechamento_mes_anterior", np.nan)
        if ticker in prices:
            entry, entry_price_date, current, price_date, ret = return_from_single_adjusted_series(
                prices[ticker], entry_date, today
            )
        else:
            entry, entry_price_date, current, price_date, ret = np.nan, None, np.nan, None, np.nan
        rows.append(
            {
                "ticker": ticker,
                "peso_recomendado": weight,
                "preco_entrada": entry,
                "preco_entrada_recomendado": recommended_entry,
                "data_preco_entrada": entry_price_date.date().isoformat() if entry_price_date is not None else "",
                "preco_atual": current,
                "data_avaliacao": price_date.date().isoformat() if price_date is not None else "",
                "retorno_periodo": ret,
                "contribuicao": ret * weight if pd.notna(ret) else np.nan,
                "fonte_preco": source,
                "base_retorno": "mesma_serie_ajustada" if pd.notna(ret) else "cotacao_indisponivel",
                "retorno_cdi_bruto_periodo": np.nan,
                "aliquota_ir_cdi": np.nan,
                "dias_corridos_cdi": np.nan,
                "retorno_cdi_liquido_periodo": np.nan,
            }
        )

    assets = pd.DataFrame(rows)
    ibov_entry, _ = last_price(prices["^BVSP"], entry_date)
    ibov_current, _ = last_price(prices["^BVSP"], today)
    if ibov_entry <= 0 or not np.isfinite(ibov_entry) or not np.isfinite(ibov_current):
        raise RuntimeError("IBOV incompleto; parcial oficial nao publicada")
    ibov_return = ibov_current / ibov_entry - 1.0
    if assets["retorno_periodo"].isna().any():
        raise RuntimeError("Ativo sem retorno; parcial oficial nao publicada")
    capital = float(execution["capital_reference"])
    executable, _removed, allocation = executable_portfolio(
        portfolio, capital, float(execution["min_weight_default"]),
        bool(execution["fractional_default"]), int(execution["max_stocks"]),
    )
    official_return, executable_assets = practical_partial_return(executable, assets, cdi_net)
    if not np.isfinite(official_return):
        raise RuntimeError("Retorno executavel incompleto; parcial oficial nao publicada")
    raw_return = float(assets["contribuicao"].sum())
    if abs(executable_assets["peso_executavel"].sum() - 1.0) > 1e-8:
        raise RuntimeError("Pesos executaveis nao somam 100%; parcial oficial nao publicada")

    summary = pd.DataFrame(
        [
            {"metrica": "mes", "valor": mes_key},
            {"metrica": "arquivo_forward_usado", "valor": forward.name},
            {"metrica": "versao_modelo", "valor": manifest["version"]},
            {"metrica": "calculo_oficial", "valor": "executavel_top15_capital_10000"},
            {"metrica": "data_entrada", "valor": entry_date.date().isoformat()},
            {"metrica": "data_solicitada", "valor": requested_date.date().isoformat()},
            {"metrica": "data_corte_comum", "valor": today.date().isoformat()},
            {"metrica": "data_avaliacao_parcial", "valor": today.date().isoformat()},
            {"metrica": "status", "valor": period_status},
            {"metrica": "cdi_oficial_ate", "valor": official_cdi_end.date().isoformat()},
            {"metrica": "cdi_pregoes_estimados", "valor": estimated_days},
            {"metrica": "fonte_precos", "valor": source},
            {"metrica": "consulta_rede_autorizada", "valor": bool(args.allow_network)},
            {"metrica": "capital_referencia", "valor": capital},
            {"metrica": "quantidade_acoes_executavel", "valor": int((~executable_assets["ticker"].eq("CDI")).sum())},
            {"metrica": "retorno_modelo_executavel", "valor": official_return},
            {"metrica": "retorno_carteira_parcial_aplicada", "valor": official_return},
            {"metrica": "retorno_bruto_recomendacoes_diagnostico", "valor": raw_return},
            {"metrica": "retorno_ibov_parcial", "valor": ibov_return},
            {"metrica": "alfa_parcial_vs_ibov", "valor": official_return - ibov_return},
            {"metrica": "exposicao_acoes", "valor": allocation["stock_value"] / capital},
            {"metrica": "peso_defensivo_cdi", "valor": allocation["cdi_value"] / capital},
            {"metrica": "retorno_cdi_bruto_periodo", "valor": cdi_gross},
            {"metrica": "aliquota_ir_cdi", "valor": cdi_ir_rate},
            {"metrica": "retorno_cdi_liquido_periodo", "valor": cdi_net},
            {"metrica": "fonte_cdi", "valor": cdi_source},
            {"metrica": "acoes_sem_cotacao", "valor": ""},
            {"metrica": "base_retorno_acoes", "valor": "mesma serie ajustada yfinance para entrada e avaliacao"},
        ]
    )

    output = EXCEL_DIR / f"parcial_carteira_forward_{year:04d}_{month:02d}_v{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        summary.to_excel(writer, sheet_name="Resumo Parcial", index=False)
        assets.to_excel(writer, sheet_name="Ativos", index=False)
        executable_assets.to_excel(writer, sheet_name="Carteira Executavel", index=False)
        cdi_daily.to_excel(writer, sheet_name="CDI Diario", index=False)
        build_daily_series(executable_assets, prices, cdi_daily, entry_date, today).to_excel(writer, sheet_name="Serie Diaria", index=False)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"forward_partial_{year:04d}_{month:02d}_{datetime.now():%Y%m%d_%H%M%S}.log"
    lines = [
        f"Parcial forward {mes_key}",
        f"Arquivo forward usado: {forward.name}",
        f"Fonte precos: {source}",
        f"Data entrada: {entry_date.date().isoformat()}",
        f"Data de corte comum: {today.date().isoformat()}",
        f"Acoes executaveis: {int((~executable_assets['ticker'].eq('CDI')).sum())}; peso CDI: {allocation['cdi_value'] / capital:.2%}",
        f"CDI fonte: {cdi_source}",
        f"CDI bruto periodo: {cdi_gross:.4%}" if pd.notna(cdi_gross) else "CDI bruto periodo: n/a",
        f"IR CDI: {cdi_ir_rate:.2%}; CDI liquido periodo: {cdi_net:.4%}" if pd.notna(cdi_net) else f"IR CDI: {cdi_ir_rate:.2%}; CDI liquido periodo: n/a",
        f"Retorno oficial executavel: {official_return:.2%}",
        f"Retorno bruto das recomendacoes (diagnostico): {raw_return:.2%}",
        f"Retorno IBOV parcial: {ibov_return:.2%}",
        f"Alfa parcial: {official_return - ibov_return:.2%}",
        f"Arquivo gerado: {output}",
    ]
    log_path.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print(f"Log gerado: {log_path}")


if __name__ == "__main__":
    main()



