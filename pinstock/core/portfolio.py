"""포트폴리오 평가금액/손익 계산."""


def is_us_stock(stock: dict) -> bool:
    market = str(stock.get("market") or "").strip().upper()
    currency = str(stock.get("currency") or "").strip().upper()
    return market == "US" or currency == "USD"


def is_index(item: dict) -> bool:
    """관심종목 항목이 지수(코스피/코스닥/해외 지수)인지 여부.

    지수는 관심종목에만 존재하며 가격 표시 포맷·시세 라우팅이 종목과 다르다.
    """
    return str(item.get("type") or "").strip().lower() == "index"


def is_fx(item: dict) -> bool:
    """관심종목 항목이 환율(원/달러 등)인지 여부. 지수처럼 관심종목에만 존재한다."""
    return str(item.get("type") or "").strip().lower() == "fx"


# 미국 종목 이름 표시 방식 ("name" = 풀네임, "ticker" = 티커).
# 앱 전체에 하나뿐인 화면 설정이라 위젯마다 들고 다니지 않고 여기 한 곳에 둔다.
# 매니저가 설정을 불러오거나 토글할 때 set_us_name_mode 로 바꾸고, 각 위젯은 그린 뒤
# refresh_name() 으로 다시 그린다. 저장된 item["name"] 은 건드리지 않는다
# (시세 조회 때마다 API 이름으로 덮어써지므로 표시할 때만 바꿔야 한다).
_us_name_mode = "name"


def set_us_name_mode(mode: str) -> None:
    global _us_name_mode
    _us_name_mode = "ticker" if mode == "ticker" else "name"


def get_us_name_mode() -> str:
    return _us_name_mode


def display_name(item: dict) -> str:
    """화면에 보여줄 종목 이름. 티커 모드면 미국 종목만 코드(티커)로 바꾼다.
    지수·환율은 코드가 '^GSPC' 같은 내부 기호라 티커 모드여도 이름을 그대로 쓴다."""
    code = str(item.get("code") or "")
    if (_us_name_mode == "ticker" and code and is_us_stock(item)
            and not is_index(item) and not is_fx(item)):
        return code.upper()
    return item.get("name") or code


def format_watch_price(item: dict, price: float) -> str:
    """관심종목 현재가 표시 포맷 (macOS 팝오버·Windows 위젯 공용).
    지수·환율은 소수 2자리, 해외 종목은 4자리, 국내 종목은 정수."""
    if is_index(item) or is_fx(item):
        return f"{price:,.2f}"
    if is_us_stock(item):
        return f"{price:,.4f}"
    return f"{price:,.0f}"


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _to_int(value, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return default


def stock_metrics(
    stock: dict,
    current_price: float | int | None = None,
    usd_krw_rate: float | int | None = None,
) -> dict:
    """단일 종목의 원화 기준 투자/평가/손익을 계산한다.

    한국 주식은 기존처럼 평단가/현재가를 원화로 계산한다. 미국 주식은
    avg_price/current_price 를 USD 로 보고, 매수환율(buy_exchange_rate)과
    현재환율(usd_krw_rate)을 적용해 원화 기준 손익을 계산한다.
    """
    avg_price = _to_float(stock.get("avg_price"))
    quantity = _to_float(stock.get("quantity"))
    price = _to_float(current_price, avg_price) or avg_price

    if not is_us_stock(stock):
        invest = avg_price * quantity
        eval_ = price * quantity
        profit = eval_ - invest
        profit_rate = (profit / invest * 100.0) if invest else 0.0
        return {
            "invest": round(invest),
            "eval": round(eval_),
            "profit": round(profit),
            "profit_rate": profit_rate,
            "profit_rate_stock": profit_rate,
            "stock_profit": round(profit),
            "fx_profit": 0,
            "current_rate": 1.0,
            "buy_rate": 1.0,
        }

    current_rate = _to_float(usd_krw_rate)
    buy_rate = _to_float(stock.get("buy_exchange_rate"), current_rate)
    if current_rate <= 0:
        current_rate = buy_rate
    if buy_rate <= 0:
        buy_rate = current_rate
    if current_rate <= 0:
        current_rate = 1.0
    if buy_rate <= 0:
        buy_rate = 1.0

    invest = avg_price * quantity * buy_rate
    eval_ = price * quantity * current_rate
    profit = eval_ - invest
    stock_profit = (price - avg_price) * quantity * buy_rate
    fx_profit = price * quantity * (current_rate - buy_rate)
    profit_rate = (profit / invest * 100.0) if invest else 0.0
    profit_rate_stock = ((price - avg_price) / avg_price * 100.0) if avg_price else 0.0

    return {
        "invest": round(invest),
        "eval": round(eval_),
        "profit": round(profit),
        "profit_rate": profit_rate,
        "profit_rate_stock": profit_rate_stock,
        "stock_profit": round(stock_profit),
        "fx_profit": round(fx_profit),
        "current_rate": current_rate,
        "buy_rate": buy_rate,
    }


def buy_preview(
    stock: dict,
    add_quantity: float | int,
    current_price: float | int | None = None,
    usd_krw_rate: float | int | None = None,
) -> dict:
    """현재가로 추가 매수했을 때의 예상 보유 상태와 손익 지표를 계산한다."""
    avg_price = _to_float(stock.get("avg_price"))
    quantity = _to_float(stock.get("quantity"))
    add_qty = max(0.0, _to_float(add_quantity))
    price = _to_float(current_price, avg_price) or avg_price
    new_quantity = quantity + add_qty
    if new_quantity > 0:
        new_avg_price = ((avg_price * quantity) + (price * add_qty)) / new_quantity
    else:
        new_avg_price = avg_price

    preview_stock = dict(stock)
    preview_stock["avg_price"] = new_avg_price
    preview_stock["quantity"] = new_quantity
    if is_us_stock(stock) and add_qty > 0 and new_avg_price > 0 and new_quantity > 0:
        current_metrics = stock_metrics(stock, price, usd_krw_rate)
        current_rate = current_metrics["current_rate"]
        old_invest = avg_price * quantity * current_metrics["buy_rate"]
        add_invest = price * add_qty * current_rate
        new_buy_rate = (old_invest + add_invest) / (new_avg_price * new_quantity)
        if new_buy_rate > 0:
            preview_stock["buy_exchange_rate"] = round(new_buy_rate, 4)

    current_metrics = stock_metrics(stock, price, usd_krw_rate)
    preview_metrics = stock_metrics(preview_stock, price, usd_krw_rate)
    return {
        "stock": preview_stock,
        "current_metrics": current_metrics,
        "preview_metrics": preview_metrics,
        "current_avg_price": avg_price,
        "preview_avg_price": new_avg_price,
        "current_quantity": quantity,
        "preview_quantity": new_quantity,
        "current_price": price,
        "avg_price_delta": new_avg_price - avg_price,
        "profit_rate_delta": (
            preview_metrics["profit_rate"] - current_metrics["profit_rate"]
        ),
    }


def merge_holdings(base: dict, incoming: dict) -> dict:
    """같은 계좌·같은 종목의 두 보유분을 하나로 합친다 (base 를 제자리 수정).

    계좌 이동으로만 생기는 상황이다 — 종목 추가는 (code, account_id) 중복을 막는다.
    평단가는 수량 가중평균, 수량은 합. base 의 uid·pos·이름을 유지하므로 화면에서는
    "옮겨온 쪽이 원래 있던 항목에 흡수된다".

    미국 주식의 매수환율도 매입원가(원화) 기준으로 다시 잡는다 — 물타기(buy_preview)와
    같은 계산이다. 한쪽에만 환율이 기록돼 있으면 통째로 버린다: 반쪽 환율로 전체를
    환산하면 기록이 없는 쪽 매입원가가 그만큼 틀어지고, 키가 없으면 현재 환율로
    폴백해 최소한 일관된 값이 된다.
    """
    bq = _to_float(base.get("quantity"))
    iq = _to_float(incoming.get("quantity"))
    ba = _to_float(base.get("avg_price"))
    ia = _to_float(incoming.get("avg_price"))
    total_qty = bq + iq
    new_avg = ((ba * bq) + (ia * iq)) / total_qty if total_qty > 0 else ba

    us = is_us_stock(base)
    br = _to_float(base.get("buy_exchange_rate"))
    ir = _to_float(incoming.get("buy_exchange_rate"))
    if us and br > 0 and ir > 0 and new_avg > 0 and total_qty > 0:
        invest_krw = (ba * bq * br) + (ia * iq * ir)
        new_rate = invest_krw / (new_avg * total_qty)
        if new_rate > 0:
            base["buy_exchange_rate"] = round(new_rate, 4)
    else:
        base.pop("buy_exchange_rate", None)

    base["avg_price"] = round(new_avg, 4) if us else int(round(new_avg))
    base["quantity"] = round(total_qty, 3)
    # 한쪽이라도 표시 중이면 합친 결과도 표시한다 (숨김은 보수적으로 풀어 준다)
    if not incoming.get("hidden", False):
        base["hidden"] = False
    return base


def portfolio_totals(
    stocks: list[dict],
    current_prices: dict | None = None,
    usd_krw_rate: float | int | None = None,
    *,
    include_hidden: bool = False,
) -> dict:
    prices = current_prices or {}
    total_invest = 0
    total_eval = 0
    holdings: list[dict] = []

    for stock in stocks:
        if not include_hidden and stock.get("hidden", False):
            continue
        code = stock.get("code")
        metrics = stock_metrics(stock, prices.get(code), usd_krw_rate)
        total_invest += metrics["invest"]
        total_eval += metrics["eval"]
        holdings.append({
            "name":        stock.get("name", code),
            "profit":      metrics["profit"],
            "profit_rate": metrics["profit_rate"],
            "stock":       stock,
            "metrics":     metrics,
        })

    profit = total_eval - total_invest
    profit_rate = (profit / total_invest * 100.0) if total_invest else 0.0
    return {
        "total_invest": total_invest,
        "total_eval": total_eval,
        "profit": profit,
        "profit_rate": profit_rate,
        "holdings": holdings,
    }
