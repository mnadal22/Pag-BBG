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
from concurrent.futures import ThreadPoolExecutor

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


def batch_prices(tickers: list[str], start: str, chunk: int = 80) -> dict[str, pd.Series]:
    """Precios de cierre en lotes (pocas consultas a Yahoo), con reintentos si limita."""
    out = {}
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        for attempt in range(4):
            try:
                df = yf.download(part, start=start, interval="1d", auto_adjust=False, progress=False, threads=False, group_by="column")
                close = df["Close"] if df is not None and not df.empty else pd.DataFrame()
                if isinstance(close, pd.Series):
                    close = close.to_frame(part[0])
                for tk in part:
                    if tk in close.columns and not close[tk].dropna().empty:
                        s = close[tk].dropna().astype("float64")
                        s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
                        out[tk] = s[~s.index.duplicated(keep="last")]
                if sum(tk in out for tk in part) >= len(part) * 0.8:
                    break
            except Exception as e:  # noqa: BLE001
                log.info("    lote de precios falló (%s), reintento", e)
            time.sleep(20 * (attempt + 1))
        time.sleep(3)
    return out


PRICES: dict[str, pd.Series] = {}
_FX: dict[str, float | None] = {}


def fx(src: str, dst: str) -> float | None:
    """Tipo de cambio actual src→dst (unidades de dst por 1 src) desde Yahoo, con caché."""
    if not src or src == dst:
        return 1.0
    k = f"{src}{dst}"
    if k not in _FX:
        try:
            h = yf.Ticker(f"{k}=X").history(period="5d")["Close"].dropna()
            _FX[k] = float(h.iloc[-1]) if len(h) else None
        except Exception:  # noqa: BLE001
            _FX[k] = None
    return _FX[k]


def stock(ticker: str, start: str) -> tuple[dict, dict[str, pd.Series]]:
    t = yf.Ticker(ticker)
    out: dict[str, pd.Series] = {}

    close = PRICES.get(ticker)
    if close is None:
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

    # Bolsa de Londres: Yahoo cotiza en peniques (GBp). Se pasa todo a libras para que precio, UPA y PER cuadren.
    if info.get("currency") in ("GBp", "GBX"):
        close = close / 100.0
        out[ticker] = close
        info["currency"] = "GBP"
        info["px_scale"] = 0.01
        for k in ("hi52", "lo52", "target"):
            if isinstance(info.get(k), float):
                info[k] = info[k] / 100.0
        if info.get("shares"):
            info["mcap"] = float(close.iloc[-1]) * info["shares"]
        # UPA y valor libro vienen en la moneda de reporte (a veces USD): se convierten a libras
        rate = fx(info.get("fin_currency") or "GBP", "GBP")
        if rate:
            if isinstance(info.get("bvps"), float) and info["bvps"] > 0:
                info["pb"] = float(close.iloc[-1]) / (info["bvps"] * rate)
            if isinstance(info.get("eps"), float) and info["eps"] > 0:
                info["pe"] = float(close.iloc[-1]) / (info["eps"] * rate)

    same_ccy = not info.get("fin_currency") or not info.get("currency") or info["fin_currency"] == info["currency"]

    # Capitalización: precio × acciones (histórico si existe; si no, acciones actuales)
    shares = None  # se usan las acciones actuales (menos consultas a Yahoo)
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


def wiki_universe() -> dict[str, list[str]]:
    """Constituyentes actuales del S&P 500 y Nasdaq 100 desde Wikipedia (tickers en formato Yahoo)."""
    import io
    import requests
    ua = {"User-Agent": "Mozilla/5.0 (terminal-indicadores; datos para uso personal)"}
    page = lambda u: io.StringIO(requests.get(u, headers=ua, timeout=30).text)
    out = {}
    try:
        t = pd.read_html(page("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"), attrs={"id": "constituents"})[0]
        out["Acciones EE.UU."] = [str(x).replace(".", "-").strip() for x in t["Symbol"]]
    except Exception as e:  # noqa: BLE001
        log.error("  no se pudo leer S&P 500 de Wikipedia: %s", e)
    try:
        for t in pd.read_html(page("https://en.wikipedia.org/wiki/Nasdaq-100")):
            col = [c for c in t.columns if str(c).lower() in ("ticker", "symbol")]
            if col and len(t) > 90:
                out["Nasdaq 100"] = [str(x).replace(".", "-").strip() for x in t[col[0]]]
                break
    except Exception as e:  # noqa: BLE001
        log.error("  no se pudo leer Nasdaq 100 de Wikipedia: %s", e)
    return out


def screen_metrics(s: dict[str, pd.Series], tk: str, info: dict) -> dict:
    """Métricas para el screener calculadas con la historia."""
    m = {}
    pe = s.get(f"{tk}__PE")
    if pe is not None and len(pe) > 20:
        end = pe.index[-1]
        for yrs, k in ((5, "pe5"), (10, "pe10"), (99, "peAll")):
            w = pe[pe.index >= end - pd.DateOffset(years=yrs)]
            if len(w) > 10:
                m[k] = float(w.mean())
    eps = s.get(f"{tk}__EPS")
    if eps is not None and len(eps) >= 2:
        e = eps.dropna()
        for yrs, k in ((5, "eps_cagr5"), (99, "eps_cagr")):
            w = e[e.index >= e.index[-1] - pd.DateOffset(years=yrs)]
            if len(w) >= 2 and w.iloc[0] > 0 and w.iloc[-1] > 0:
                y = (w.index[-1] - w.index[0]).days / 365.25
                if y >= 0.9:
                    m[k] = float((w.iloc[-1] / w.iloc[0]) ** (1 / y) - 1)
        # volatilidad del crecimiento anual del BPA (para clasificar cíclicas)
        yearly = e.resample("YE").last().dropna()
        g = yearly.pct_change().dropna()
        g = g[(yearly.shift(1).dropna() > 0).reindex(g.index, fill_value=False)]
        if len(g) >= 2:
            m["eps_vol"] = float(g.std())
            m["eps_neg_years"] = int((g < 0).sum())
    ni = s.get(f"{tk}__NI")
    if ni is not None and len(ni):
        m["ni_last"] = float(ni.iloc[-1])
    return m


def run(cfg: dict, start: str) -> tuple[list[dict], dict[str, pd.Series], dict, dict[str, str]]:
    """Devuelve (metadatos, series, fichas, estados)."""
    metas, series, fund, status = [], {}, {}, {}
    groups = [dict(g) for g in cfg.get("groups", [])]
    if cfg.get("wikipedia", True):
        wk = wiki_universe()
        seen = {tk for g in groups for tk in g["tickers"]}
        for cat in ("Acciones EE.UU.", "Nasdaq 100"):
            extra = [t for t in wk.get(cat, []) if t not in seen]
            seen.update(extra)
            if not extra:
                continue
            tgt = next((g for g in groups if g["cat"] == "Acciones EE.UU."), None)
            if tgt is None:
                groups.append({"cat": "Acciones EE.UU.", "tickers": extra})
            else:
                tgt["tickers"] = list(tgt["tickers"]) + extra
    jobs = [(g["cat"], tk) for g in groups for tk in g["tickers"]]
    log.info("  universo de acciones: %d", len(jobs))

    PRICES.clear()
    PRICES.update(batch_prices([tk for _, tk in jobs], start))
    log.info("  precios en lote: %d de %d", len(PRICES), len(jobs))

    def work(job):
        cat, tk = job
        err = None
        for attempt in range(3):
            try:
                info, s = stock(tk, start)
                if not info.get("short") and not info.get("name") and attempt < 2:
                    raise RuntimeError("Too Many Requests (ficha vacía)")
                return cat, tk, info, s, None
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep((30 if "Too Many" in str(e) or "Rate" in str(e) else 3) * (attempt + 1))
        return cat, tk, None, None, err

    with ThreadPoolExecutor(max_workers=int(cfg.get("workers", 3))) as ex:
        results = list(ex.map(work, jobs))
    prev = cfg.get("_prev") or ([], {}, {}, {})
    p_metas = {}
    for mm in prev[0]:
        p_metas.setdefault(mm.get("group") or mm["id"], []).append(mm)
    for cat, tk, info, s, err in results:
        if err is not None:
            if tk in prev[2] and tk in p_metas:
                fund[tk] = prev[2][tk]
                for mm in p_metas[tk]:
                    if mm["id"] in prev[1]:
                        series[mm["id"]] = prev[1][mm["id"]]; metas.append(mm); status[mm["id"]] = "ok"
                log.info("  ~   %-14s se reutiliza el dato anterior (%s)", tk, err)
            else:
                status[tk] = f"error: {err}"
                log.error("  ERR %-14s %s", tk, err)
            continue
        if not info.get("short") and not info.get("name") and tk in prev[2]:
            info = {**prev[2][tk], **{k: v for k, v in info.items() if v is not None}}
        info.update(screen_metrics(s, tk, info))
        fund[tk] = info
        name = info.get("short") or info.get("name") or tk
        ccy = info.get("currency") or ""
        base = {"cat": cat, "src": "yahoo", "group": tk}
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
                metas.append({"id": sid, "name": nm, "unit": unit, "dec": dec, "tab": tab, "code": tk, "sub": sid != tk, **base})
                status[sid] = "ok"
    log.info("  ok  acciones: %d de %d", len(fund), len(jobs))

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


ETF_INFO: dict = {}
ETF_KEYS = {"longName": "name", "shortName": "short", "category": "category", "fundFamily": "family", "currency": "currency",
            "totalAssets": "aum", "netExpenseRatio": "expense", "annualReportExpenseRatio": "expense_ar", "yield": "yield",
            "dividendYield": "dy", "trailingPE": "pe", "beta3Year": "beta", "ytdReturn": "ytd_ret",
            "threeYearAverageReturn": "ret3y", "fiveYearAverageReturn": "ret5y", "navPrice": "nav", "legalType": "legal"}


def etf_info(ticker: str) -> dict:
    t = yf.Ticker(ticker)
    info = {}
    try:
        raw = {}
        for attempt in range(3):
            try:
                raw = t.info or {}
                if raw.get("shortName") or raw.get("longName"):
                    break
            except Exception as e:  # noqa: BLE001
                if "Too Many" not in str(e) and "Rate" not in str(e):
                    raise
            time.sleep(30 * (attempt + 1))
        info = {v: (raw.get(k) if isinstance(raw.get(k), str) else _num(raw.get(k))) for k, v in ETF_KEYS.items()}
        if info.get("expense") is None and info.get("expense_ar") is not None:
            info["expense"] = info["expense_ar"] * 100 if info["expense_ar"] < 0.05 else info["expense_ar"]
        incep = raw.get("fundInceptionDate")
        if incep:
            info["inception"] = pd.to_datetime(incep, unit="s").strftime("%Y-%m-%d")
    except Exception as e:  # noqa: BLE001
        log.info("    info ETF no disponible %s: %s", ticker, e)
    try:
        fd = t.funds_data
        th = fd.top_holdings
        if th is not None and not th.empty:
            col = [c for c in th.columns if "Percent" in c or "%" in c]
            info["holdings"] = [{"symbol": str(i), "name": str(r.get("Name", "")), "pct": _num(r[col[0]]) if col else None}
                                for i, r in th.head(15).iterrows()]
        sw = fd.sector_weightings
        if sw:
            info["sectors"] = {k: _num(v) for k, v in sw.items() if _num(v)}
        ac = getattr(fd, "asset_classes", None)
        if ac:
            info["assets"] = {k: _num(v) for k, v in ac.items() if _num(v)}
    except Exception as e:  # noqa: BLE001
        log.info("    composición no disponible %s: %s", ticker, e)
    info["etf"] = True
    return info


def run_etfs(cfg: dict, start: str) -> tuple[list[dict], dict[str, pd.Series], dict, dict[str, str]]:
    metas, series, fund, status = [], {}, {}, {}
    groups = cfg.get("etf_groups", []) or []
    tickers = [tk for g in groups for tk in g["tickers"]]
    if not tickers:
        return metas, series, fund, status
    global ETF_INFO
    px = batch_prices(tickers, start)
    with ThreadPoolExecutor(max_workers=3) as ex:
        ETF_INFO = dict(zip(tickers, ex.map(etf_info, tickers)))
    prev = cfg.get("_prev") or ([], {}, {}, {})
    for g in groups:
        for tk in g["tickers"]:
            s = px.get(tk)
            if s is None and tk in prev[1]:
                s = prev[1][tk]
            if s is None:
                status[tk] = "error: sin precios"
                log.error("  ERR %-8s sin precios", tk)
                continue
            info = ETF_INFO.get(tk) or {"etf": True}
            if not info.get("short") and tk in prev[2]:
                info = prev[2][tk]
            fund[tk] = info
            series[tk] = s
            metas.append({"id": tk, "name": info.get("short") or info.get("name") or tk, "cat": g["cat"], "src": "yahoo",
                          "code": tk, "unit": info.get("currency") or "USD", "dec": 2, "group": tk, "etf": True, "tab": "Precio"})
            status[tk] = "ok"
    log.info("  ok  ETFs: %d de %d", sum(1 for t in tickers if status.get(t) == "ok"), len(tickers))
    return metas, series, fund, status
