"""Fundamentals por acción (yfinance) y valorización histórica del S&P 500 (datos de Robert Shiller).

Por cada ticker genera series:
  <T>          precio de cierre diario
  <T>__MCAP    capitalización bursátil ≈ precio × acciones en circulación
  <T>__EPS     UPA de los últimos 12 meses (suma de los 4 últimos trimestres reportados)
  <T>__PE      PER histórico = precio / UPA 12m (solo si la UPA es positiva)
  <T>__NI      utilidad neta (anual y trimestral)
  <T>__REV     ventas (anual y trimestral)
y un diccionario con la ficha actual (market cap, PER, UPA, dividendos, sector, etc.).
"""
import logging
import math
import time

import numpy as np
import pandas as pd
import yfinance as yf

log = logging.getLogger("ingest")

INFO_KEYS = {
    "longName": "name", "shortName": "short", "sector": "sector", "industry": "industry", "country": "country",
    "currency": "currency", "financialCurrency": "fin_currency", "marketCap": "mcap", "enterpriseValue": "ev",
    "trailingPE": "pe", "forwardPE": "fpe", "pegRatio": "peg", "priceToBook": "pb", "priceToSalesTrailing12Months": "ps",
    "enterpriseToEbitda": "ev_ebitda", "trailingEps": "eps", "forwardEps": "feps", "bookValue": "bvps",
    "dividendYield": "dy", "dividendRate": "div", "payoutRatio": "payout", "beta": "beta",
    "profitMargins": "margin", "grossMargins": "gross_margin", "operatingMargins": "op_margin",
    "returnOnEquity": "roe", "returnOnAssets": "roa", "debtToEquity": "de", "totalRevenue": "revenue",
    "revenueGrowth": "rev_growth", "earningsGrowth": "eps_growth", "freeCashflow": "fcf", "totalCash": "cash",
    "totalDebt": "debt", "sharesOutstanding": "shares", "fiftyTwoWeekHigh": "hi52", "fiftyTwoWeekLow": "lo52",
    "targetMeanPrice": "target", "recommendationKey": "reco", "numberOfAnalystOpinions": "n_analysts",
    "fullTimeEmployees": "employees",
}


def _num(x):
    try:
        x = float(x)
        return None if math.isnan(x) or math.isinf(x) else x
    except (TypeError, ValueError):
        return None


def _row(df: pd.DataFrame, names: list[str]) -> pd.Series | None:
    if df is None or df.empty:
        return None
    for n in names:
        if n in df.index:
            s = pd.to_numeric(df.loc[n], errors="coerce").dropna()
            if not s.empty:
                s.index = pd.to_datetime(s.index).tz_localize(None)
                return s.sort_index()
    return None


def _eps_quarterly(t: yf.Ticker) -> pd.Series | None:
    """UPA trimestral reportada, lo más larga posible."""
    try:
        ed = t.get_earnings_dates(limit=60)
        if ed is not None and not ed.empty and "Reported EPS" in ed.columns:
            s = pd.to_numeric(ed["Reported EPS"], errors="coerce").dropna()
            if len(s) >= 4:
                s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
                s = s[~s.index.duplicated()].sort_index()
                return s
    except Exception as e:  # noqa: BLE001
        log.info("    earnings_dates no disponible: %s", e)
    q = _row(t.quarterly_income_stmt, ["Diluted EPS", "Basic EPS"])
    return q if q is not None and len(q) >= 4 else None


def stock(ticker: str, start: str) -> tuple[dict, dict[str, pd.Series]]:
    t = yf.Ticker(ticker)
    out: dict[str, pd.Series] = {}

    px = t.history(start=start, interval="1d", auto_adjust=False)
    if px is None or px.empty:
        raise RuntimeError("sin precios")
    close = px["Close"].dropna()
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    close = close[~close.index.duplicated(keep="last")]
    out[ticker] = close

    info = {}
    try:
        raw = t.info or {}
        info = {v: (raw.get(k) if isinstance(raw.get(k), str) else _num(raw.get(k))) for k, v in INFO_KEYS.items()}
        ts = raw.get("earningsTimestamp") or raw.get("earningsTimestampStart")
        if ts:
            info["next_earnings"] = pd.to_datetime(ts, unit="s").strftime("%Y-%m-%d")
    except Exception as e:  # noqa: BLE001
        log.info("    info no disponible: %s", e)

    same_ccy = not info.get("fin_currency") or not info.get("currency") or info["fin_currency"] == info["currency"]

    # Capitalización: precio × acciones (histórico si existe; si no, acciones actuales)
    shares = None
    try:
        sh = t.get_shares_full(start=start)
        if sh is not None and not sh.empty:
            sh.index = pd.to_datetime(sh.index).tz_localize(None).normalize()
            shares = sh[~sh.index.duplicated(keep="last")].sort_index()
    except Exception:  # noqa: BLE001
        pass
    if shares is not None and len(shares) > 3:
        sh_d = shares.reindex(close.index.union(shares.index)).ffill().bfill().reindex(close.index)
        out[f"{ticker}__MCAP"] = (close * sh_d).dropna()
    elif info.get("shares"):
        out[f"{ticker}__MCAP"] = close * info["shares"]

    # UPA 12m y PER histórico
    if same_ccy:
        q = _eps_quarterly(t)
        if q is not None:
            ttm = q.rolling(4).sum().dropna()
            if not ttm.empty:
                out[f"{ticker}__EPS"] = ttm
                e_d = ttm.reindex(close.index.union(ttm.index)).ffill().reindex(close.index)
                pe = close / e_d.where(e_d > 0)
                pe = pe[(pe > 0) & (pe < 500)].dropna()
                if len(pe) > 20:
                    out[f"{ticker}__PE"] = pe
        else:
            a = _row(t.income_stmt, ["Diluted EPS", "Basic EPS"])
            if a is not None and len(a) >= 2:
                out[f"{ticker}__EPS"] = a
                e_d = a.reindex(close.index.union(a.index)).ffill().reindex(close.index)
                pe = close / e_d.where(e_d > 0)
                pe = pe[(pe > 0) & (pe < 500)].dropna()
                if len(pe) > 20:
                    out[f"{ticker}__PE"] = pe

    # Beneficios y ventas (anual + trimestral)
    for key, names in (("NI", ["Net Income", "Net Income Common Stockholders"]), ("REV", ["Total Revenue", "Operating Revenue"])):
        parts = [s for s in (_row(t.income_stmt, names), _row(t.quarterly_income_stmt, names)) if s is not None]
        if parts:
            # anual y trimestral se guardan separados para no mezclarlos en un mismo gráfico
            out[f"{ticker}__{key}"] = parts[0]
            if len(parts) > 1:
                out[f"{ticker}__{key}Q"] = parts[1]
    return info, out


def shiller() -> dict[str, pd.Series]:
    """PER, CAPE, utilidades y dividendos del S&P 500 desde 1871 (datos públicos de Robert Shiller)."""
    urls = [
        "http://www.econ.yale.edu/~shiller/data/ie_data.xls",
        "https://www.econ.yale.edu/~shiller/data/ie_data.xls",
    ]
    last_err = None
    for u in urls:
        try:
            df = pd.read_excel(u, sheet_name="Data", header=None, engine="xlrd")
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
    else:
        raise RuntimeError(f"no se pudo leer Shiller: {last_err}")
    hdr = df.index[df.iloc[:, 0].astype(str).str.strip().eq("Date")][0]
    names = [str(x).strip() for x in df.iloc[hdr]]
    data = df.iloc[hdr + 1:].copy()
    data.columns = range(len(names))

    def col(label):
        for i, n in enumerate(names):
            if n == label:
                return i
        for i, n in enumerate(names):
            if label.lower() in n.lower():
                return i
        return None

    d = pd.to_numeric(data[0], errors="coerce")
    ok = d.notna()
    yrs = d[ok].apply(lambda x: f"{x:.2f}")
    idx = pd.to_datetime(yrs.str[:4] + "-" + yrs.str[5:7] + "-01", errors="coerce")
    get = lambda i: pd.Series(pd.to_numeric(data.loc[ok, i], errors="coerce").values, index=idx).dropna()
    P, D, E = get(1), get(2), get(3)
    out = {"SPXPRICE_SH": P}
    if not E.empty:
        out["SPXEPS"] = E
        pe = (P / E.where(E > 0)).dropna()
        out["SPXPE"] = pe
        out["SPXEY"] = (E / P * 100).dropna()
    if not D.empty:
        out["SPXDY"] = (D / P * 100).dropna()
    ci = col("CAPE")
    if ci is not None:
        out["SPXCAPE"] = get(ci)
    return {k: v[v.index.notna()].sort_index() for k, v in out.items() if not v.empty}


def run(cfg: dict, start: str) -> tuple[list[dict], dict[str, pd.Series], dict, dict[str, str]]:
    """Devuelve (metadatos, series, fichas, estados)."""
    metas, series, fund, status = [], {}, {}, {}
    for g in cfg.get("groups", []):
        for tk in g["tickers"]:
            try:
                info, s = stock(tk, start)
                fund[tk] = info
                name = info.get("short") or info.get("name") or tk
                ccy = info.get("currency") or ""
                base = {"cat": g["cat"], "src": "yahoo", "group": tk}
                specs = [
                    (tk, name, ccy, 2, "Precio"),
                    (f"{tk}__MCAP", f"{name} · market cap", ccy, 0, "Market cap"),
                    (f"{tk}__PE", f"{name} · PER", "x", 1, "PER"),
                    (f"{tk}__EPS", f"{name} · UPA 12m", ccy, 2, "UPA 12m"),
                    (f"{tk}__NI", f"{name} · utilidad neta anual", ccy, 0, "Utilidad anual"),
                    (f"{tk}__NIQ", f"{name} · utilidad neta trimestral", ccy, 0, "Utilidad trim."),
                    (f"{tk}__REV", f"{name} · ventas anuales", ccy, 0, "Ventas anuales"),
                    (f"{tk}__REVQ", f"{name} · ventas trimestrales", ccy, 0, "Ventas trim."),
                ]
                for sid, nm, unit, dec, tab in specs:
                    if sid in s and not s[sid].empty:
                        series[sid] = s[sid]
                        metas.append({"id": sid, "name": nm, "unit": unit, "dec": dec, "tab": tab, "code": tk,
                                      "sub": sid != tk, **base})
                        status[sid] = "ok"
                log.info("  ok  %-14s %s", tk, ", ".join(k.split("__")[-1] if "__" in k else "precio" for k in s))
            except Exception as e:  # noqa: BLE001
                status[tk] = f"error: {e}"
                log.error("  ERR %-14s %s", tk, e)
            time.sleep(0.4)

    try:
        sh = shiller()
        labels = {
            "SPXPE": ("S&P 500 · PER (Shiller)", "x", 1), "SPXCAPE": ("S&P 500 · CAPE (PER cíclico)", "x", 1),
            "SPXEPS": ("S&P 500 · utilidades por acción", "USD", 2), "SPXEY": ("S&P 500 · earnings yield", "%", 2),
            "SPXDY": ("S&P 500 · dividend yield", "%", 2),
        }
        for sid, (nm, unit, dec) in labels.items():
            if sid in sh:
                series[sid] = sh[sid]
                metas.append({"id": sid, "name": nm, "unit": unit, "dec": dec, "cat": "Valorización S&P 500",
                              "src": "shiller", "code": "ie_data"})
                status[sid] = "ok"
        log.info("  ok  Shiller: %s", ", ".join(sh))
    except Exception as e:  # noqa: BLE001
        log.error("  ERR Shiller: %s", e)
        for sid in ("SPXPE", "SPXCAPE", "SPXEPS", "SPXEY", "SPXDY"):
            status[sid] = f"error: {e}"
    return metas, series, fund, status
