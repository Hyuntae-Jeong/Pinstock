"""macOS 메뉴바 팝오버 패널.

메뉴바 ₩ 아이콘을 클릭하면 이 패널이 펼쳐진다.
구성: 포트폴리오 요약 + 종목 리스트(스크롤) + 설정 바.
"""

from datetime import datetime

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QScrollArea, QFrame, QMenu, QSlider, QApplication,
)
from PyQt6.QtCore import Qt, QPoint, QTimer, QEvent, pyqtSignal
from PyQt6.QtGui import QFont, QFontMetrics, QScreen

from ..ui_windows.theme import C, TRAY_MENU_STYLE
from ..ui_windows.chart_widget import SparklineWidget, ChartPopup, aggregate_candles
from ..core.portfolio import is_us_stock, format_watch_price, stock_metrics, display_name
from ..core.storage import ACCOUNT_FILTER_ALL, stock_in_account


# macOS 시스템 한글 폰트 (Malgun Gothic 의 Mac 대체)
_FONT_FAMILY = "Apple SD Gothic Neo"
_NUMBER_FONT_FAMILY = "Arial"


# ─── 색 유틸 (계좌 버튼/뱃지) ─────────────────────────────────────────────────
def _rgb(hex_color: str) -> tuple[int, int, int] | None:
    try:
        return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    except (ValueError, IndexError, TypeError):
        return None


def _contrast_text(hex_color: str) -> str:
    """배경 위에 얹을 글자색 — 배경 밝기로 흑/백을 고른다."""
    rgb = _rgb(hex_color)
    if rgb is None:
        return C["bg"]
    r, g, b = rgb
    return "#11111b" if (r * 299 + g * 587 + b * 114) / 1000 > 150 else "#ffffff"


def _rgba(hex_color: str, alpha: float) -> str:
    """뱃지 배경처럼 옅게 깔 때 쓰는 반투명 색."""
    rgb = _rgb(hex_color)
    if rgb is None:
        return "transparent"
    r, g, b = rgb
    return f"rgba({r}, {g}, {b}, {alpha})"


def format_quantity(value) -> str:
    try:
        qty = float(value)
    except (TypeError, ValueError):
        qty = 0.0
    text = f"{qty:,.3f}".rstrip("0").rstrip(".")
    return text or "0"


# ─── 종목 한 행 ────────────────────────────────────────────────────────────
class StockRow(QWidget):
    """팝오버 안의 한 종목 행.
    - 좌클릭: 확장 (평단/수량/투자/평가/손익/수익률)
    - 우클릭: 수정/삭제 메뉴
    """

    # 행을 가리키는 키는 code 가 아니라 uid 다 — 여러 계좌가 같은 종목을 각자
    # 보유할 수 있어서, code 로는 "계좌1 삼성전자"와 "계좌2 삼성전자"를 구분할 수
    # 없다. 메모만 예외로 code 를 보낸다 (메모는 종목에 붙지 보유분에 붙지 않는다).
    expanded_toggled = pyqtSignal(str)   # uid
    buy_requested    = pyqtSignal(str)   # uid
    edit_requested   = pyqtSignal(str)   # uid
    memo_requested   = pyqtSignal(str)   # code
    delete_requested = pyqtSignal(str)   # uid

    COMPACT_H = 52
    EXTENDED_COMPACT_H = 68
    EXPAND_H_KR = 168
    EXPAND_H_US = 222
    EXPAND_H  = EXPAND_H_KR

    def __init__(self, stock_data: dict, parent=None):
        super().__init__(parent)
        self.data = stock_data
        # 정규화를 거치면 uid 는 항상 있지만, 손으로 만든 dict 로도 행을 띄울 수
        # 있으므로 code 로 폴백해 키가 비는 일이 없게 한다.
        self.uid: str = stock_data.get("uid") or stock_data.get("code", "")
        self.current_price: float = 0
        self.usd_krw_rate: float | None = None
        self.us_return_basis: str = "krw"   # 미국 주식 수익률 표시 기준 (krw|usd)
        self.is_expanded: bool = False
        self._prev_close: float = 0.0
        self.assets_hidden: bool = False
        self._compact_height = self.COMPACT_H
        self.setFixedHeight(self.COMPACT_H)
        self._build_ui()

    def _build_ui(self):
        self.setStyleSheet(f"""
            StockRow {{
                background: {C['bg']};
            }}
            StockRow:hover {{
                background: {C['surface']};
            }}
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── 상단 compact 행: 종목명/가격/등락 | sparkline ──────────────
        self.compact = QWidget(self)
        self.compact.setFixedHeight(self.COMPACT_H)
        self.compact.setStyleSheet("background: transparent;")
        hl = QHBoxLayout(self.compact)
        hl.setContentsMargins(14, 6, 14, 6)
        hl.setSpacing(10)

        # 좌측: 종목명 + 가격행
        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(1)

        # 종목명 + 계좌 뱃지. 뱃지는 '전체' 계좌를 볼 때만 켠다 — 같은 종목이
        # 여러 계좌에 있으면 행이 여러 줄로 나오는데, 어느 계좌 것인지는 여기서만
        # 구분된다. 특정 계좌를 보는 중이면 전 행이 같은 계좌라 뱃지는 군더더기다.
        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(5)

        self.name_lbl = QLabel(display_name(self.data))
        self.name_lbl.setFont(QFont(_FONT_FAMILY, 12, QFont.Weight.Medium))
        self.name_lbl.setStyleSheet(f"color: {C['subtext']};")
        name_row.addWidget(self.name_lbl)

        self.account_lbl = QLabel()
        self.account_lbl.setFont(QFont(_FONT_FAMILY, 9, QFont.Weight.Bold))
        self.account_lbl.hide()
        name_row.addWidget(self.account_lbl)
        name_row.addStretch()
        info.addLayout(name_row)

        price_row = QHBoxLayout()
        price_row.setContentsMargins(0, 0, 0, 0)
        price_row.setSpacing(8)

        self.price_lbl = QLabel("─")
        self.price_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 13, QFont.Weight.Bold))
        self.price_lbl.setStyleSheet(f"color: {C['text']};")
        price_row.addWidget(self.price_lbl)

        self.rate_lbl = QLabel("")
        self.rate_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 11))
        self.rate_lbl.setStyleSheet(f"color: {C['subtext']};")
        price_row.addWidget(self.rate_lbl)
        price_row.addStretch()

        info.addLayout(price_row)

        extended_row = QHBoxLayout()
        extended_row.setContentsMargins(0, 0, 0, 0)
        extended_row.setSpacing(8)

        self.extended_price_lbl = QLabel("")
        self.extended_price_lbl.setFont(self.price_lbl.font())
        self.extended_price_lbl.setStyleSheet(
            f"color: {C['subtext']}; font-size: 13px; font-weight: bold;"
        )
        self.extended_price_lbl.setMinimumHeight(18)
        extended_row.addWidget(self.extended_price_lbl)

        self.extended_rate_lbl = QLabel("")
        self.extended_rate_lbl.setFont(self.rate_lbl.font())
        self.extended_rate_lbl.setStyleSheet(f"color: {C['subtext']}; font-size: 11px;")
        self.extended_rate_lbl.setMinimumHeight(18)
        extended_row.addWidget(self.extended_rate_lbl)

        self.extended_icon_lbl = QLabel("")
        self.extended_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.extended_icon_lbl.setFixedHeight(18)
        self.extended_icon_lbl.setStyleSheet("font-size: 9px; line-height: 18px;")
        extended_row.addWidget(self.extended_icon_lbl)
        extended_row.addStretch()

        self.extended_widgets = [self.extended_price_lbl, self.extended_rate_lbl, self.extended_icon_lbl]
        for widget in self.extended_widgets:
            widget.hide()
        info.addSpacing(2)
        info.addLayout(extended_row)
        hl.addLayout(info, 1)

        # 우측: sparkline
        self.sparkline = SparklineWidget(self.compact)
        hl.addWidget(self.sparkline, 0, Qt.AlignmentFlag.AlignVCenter)

        outer.addWidget(self.compact)

        # ── 확장 패널 (초기 숨김) ────────────────────────────────────────
        self.expand_panel = QWidget(self)
        self.expand_panel.setStyleSheet("background: transparent;")
        self.expand_panel.hide()

        vl = QVBoxLayout(self.expand_panel)
        vl.setContentsMargins(14, 2, 14, 10)
        vl.setSpacing(2)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"background: {C['border']}; max-height: 1px; border: none;")
        vl.addWidget(sep)
        vl.addSpacing(2)

        self.avg_row, self.avg_key, self.avg_val = self._make_detail_row(vl, "평단가")
        self.fx_row, self.fx_key, self.fx_val = self._make_detail_row(vl, "매수환율")
        self.qty_row, self.qty_key, self.qty_val = self._make_detail_row(vl, "보유수량")
        self.invest_row, self.invest_key, self.invest_val = self._make_detail_row(vl, "투자원금")
        self.eval_row, self.eval_key, self.eval_val = self._make_detail_row(vl, "평가금액")
        self.profit_row, self.profit_key, self.profit_val = self._make_detail_row(vl, "평가손익", bold=True)
        self.fx_profit_row, self.fx_profit_key, self.fx_profit_val = self._make_detail_row(vl, "환차손익")
        self.total_profit_row, self.total_profit_key, self.total_profit_val = self._make_detail_row(vl, "총 평가손익", bold=True)
        self.prate_row, self.prate_key, self.prate_val = self._make_detail_row(vl, "수익률", bold=True)

        outer.addWidget(self.expand_panel)

    def _make_detail_row(self, parent_layout, key_text: str, bold: bool = False) -> tuple[QHBoxLayout, QLabel, QLabel]:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)

        key_lbl = QLabel(key_text)
        key_lbl.setStyleSheet(f"color: {C['subtext']}; font-size: 10px;")
        key_lbl.setFixedWidth(64)
        key_lbl.setFixedHeight(16)

        val_lbl = QLabel("─")
        val_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 11, QFont.Weight.Bold if bold else QFont.Weight.Normal))
        style = f"color: {C['text']}; font-size: 11px;"
        if bold:
            style += " font-weight: bold;"
        val_lbl.setStyleSheet(style)
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        val_lbl.setFixedHeight(16)

        row.addWidget(key_lbl)
        row.addWidget(val_lbl)
        parent_layout.addLayout(row)
        return row, key_lbl, val_lbl

    @staticmethod
    def _set_row_visible(row: QHBoxLayout, visible: bool):
        for i in range(row.count()):
            item = row.itemAt(i)
            widget = item.widget()
            if widget:
                widget.setVisible(visible)

    @staticmethod
    def _local_session_icon() -> str:
        hour = datetime.now().hour
        return "☀️" if 5 <= hour < 17 else "🌙"

    @staticmethod
    def _extended_session_icon(extended: dict) -> str:
        session = str(extended.get("session") or "").upper()
        if session == "PRE":
            return "☀️"
        if session == "POST":
            return "🌙"
        return StockRow._local_session_icon()

    # ── 데이터 적용 ───────────────────────────────────────────────────────
    def apply_price(self, result: dict):
        self.data["name"] = result["name"]
        self.name_lbl.setText(display_name(self.data))
        self.current_price = result["price"]
        self._prev_close = float(result["price"] - result["change_price"])

        price = result["price"]
        rate  = result["change_rate"]
        display_price = price
        display_rate = rate
        extended = result.get("extended")
        regular_price = float(result.get("regular_price") or 0.0)
        if extended and regular_price > 0 and self._prev_close > 0:
            display_price = regular_price
            display_rate = (regular_price - self._prev_close) / self._prev_close * 100.0

        self.price_lbl.setText(
            f"{display_price:,.4f}" if is_us_stock(self.data) else f"{display_price:,.0f}"
        )

        if display_rate > 0:
            color, sign = C["red"], "▲"
        elif display_rate < 0:
            color, sign = C["blue"], "▼"
        else:
            color, sign = C["subtext"], "  "

        self.price_lbl.setStyleSheet(f"color: {color}; font-size: 13px; font-weight: bold;")
        self.rate_lbl.setText(f"{sign}{abs(display_rate):.2f}%")
        self.rate_lbl.setStyleSheet(f"color: {color}; font-size: 11px;")
        self._apply_extended_price(result)

        self._refresh_detail()

    def _apply_extended_price(self, result: dict):
        extended = result.get("extended")
        if not extended:
            for widget in self.extended_widgets:
                widget.hide()
                widget.setText("")
            self._set_compact_height(self.COMPACT_H)
            return
        rate = float(extended.get("change_rate", 0.0))
        price = float(extended.get("price", 0.0))
        if price <= 0:
            for widget in self.extended_widgets:
                widget.hide()
                widget.setText("")
            self._set_compact_height(self.COMPACT_H)
            return
        if rate > 0:
            color, sign = C["red"], "▲"
        elif rate < 0:
            color, sign = C["blue"], "▼"
        else:
            color, sign = C["subtext"], " "
        session_icon = self._extended_session_icon(extended)
        self.extended_price_lbl.setText(f"{price:,.4f}" if is_us_stock(self.data) else f"{price:,.0f}")
        self.extended_price_lbl.setStyleSheet(f"color: {color}; font-size: 13px; font-weight: bold;")
        self.extended_rate_lbl.setText(f"{sign}{abs(rate):.2f}%")
        self.extended_rate_lbl.setStyleSheet(f"color: {color}; font-size: 11px;")
        self.extended_icon_lbl.setText(session_icon)
        for widget in self.extended_widgets:
            widget.show()
        self._set_compact_height(self.EXTENDED_COMPACT_H)

    def _set_compact_height(self, height: int):
        self._compact_height = height
        if self.is_expanded:
            self.setFixedHeight(self._expanded_height())
            return
        if self.height() == height:
            return
        self.setFixedHeight(height)
        self.compact.setFixedHeight(height)

    def _expanded_height(self) -> int:
        return self.EXPAND_H + max(0, self._compact_height - self.COMPACT_H)

    def set_account_badge(self, account: dict | None):
        """행에 계좌 뱃지를 달거나 뗀다. None 이면 감춘다.

        계좌가 삭제돼 레지스트리에서 못 찾는 경우도 None 으로 들어온다 — 뱃지
        없이 행만 보이는 편이 잘못된 계좌명을 보여주는 것보다 낫다.
        """
        if not account:
            self.account_lbl.hide()
            return
        color = account.get("color") or C["blue"]
        self.account_lbl.setText(account.get("name", ""))
        self.account_lbl.setStyleSheet(
            f"color: {color}; background: {_rgba(color, 0.18)};"
            f" border-radius: 4px; padding: 1px 5px;"
        )
        self.account_lbl.show()

    def set_usd_krw_rate(self, rate: float | None):
        self.usd_krw_rate = rate
        self._refresh_detail()

    def set_us_return_basis(self, basis: str):
        self.us_return_basis = "usd" if basis == "usd" else "krw"
        self._refresh_detail()

    def refresh_name(self):
        """미국 종목 이름 표시 방식(풀네임/티커)이 바뀐 뒤 이름 라벨을 다시 채운다."""
        self.name_lbl.setText(display_name(self.data))

    def apply_minute(self, prices: list, open_price: float):
        self.sparkline.set_data(prices, open_price, self._prev_close)

    def apply_daily(self, candles: list):
        self.sparkline.set_candles(candles)

    def _refresh_detail(self):
        avg    = float(self.data.get("avg_price", 0))
        qty    = float(self.data.get("quantity", 0))
        price  = self.current_price or avg
        metrics = stock_metrics(self.data, price, self.usd_krw_rate)
        invest = metrics["invest"]
        eval_ = metrics["eval"]
        profit = metrics["profit"]
        prate = metrics["profit_rate"]

        sign  = "+" if profit >= 0 else ""
        color = C["red"] if profit >= 0 else C["blue"]

        if self.data.get("market") == "US" or self.data.get("currency") == "USD":
            self.EXPAND_H = self.EXPAND_H_US
            self._set_row_visible(self.fx_row, True)
            self._set_row_visible(self.fx_profit_row, True)
            self._set_row_visible(self.total_profit_row, True)
            self.avg_key.setText("달러 매입단가")
            self.avg_val.setText(f"{float(avg):,.4f} USD")
            self.fx_val.setText(f"{metrics['buy_rate']:,.2f} 원/USD")
            stock_profit = metrics["stock_profit"]
            fx_profit = metrics["fx_profit"]
            stock_sign = "+" if stock_profit >= 0 else ""
            stock_color = C["red"] if stock_profit >= 0 else C["blue"]
            fx_sign = "+" if fx_profit >= 0 else ""
            fx_color = C["red"] if fx_profit >= 0 else C["blue"]
            self.profit_val.setText(f"{stock_sign}{stock_profit:,} 원")
            self.profit_val.setStyleSheet(f"color: {stock_color}; font-size: 11px; font-weight: bold;")
            self.fx_profit_val.setText(f"{fx_sign}{fx_profit:,} 원")
            self.fx_profit_val.setStyleSheet(f"color: {fx_color}; font-size: 11px;")
            self.total_profit_val.setText(f"{sign}{profit:,} 원")
            self.total_profit_val.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: bold;")
            if self.us_return_basis == "usd":
                prate = metrics["profit_rate_stock"]
                self.prate_key.setText("수익률 (달러)")
            else:
                prate = metrics["profit_rate"]
                self.prate_key.setText("수익률 (원화)")
        else:
            self.EXPAND_H = self.EXPAND_H_KR
            self._set_row_visible(self.fx_row, False)
            self._set_row_visible(self.fx_profit_row, False)
            self._set_row_visible(self.total_profit_row, False)
            self.avg_key.setText("평단가")
            self.avg_val.setText(f"{int(avg):,} 원")
            self.fx_val.setText("─")
            self.fx_profit_val.setText("─")
            self.fx_profit_val.setStyleSheet(f"color: {C['text']}; font-size: 11px;")
            self.total_profit_val.setText("─")
            self.total_profit_val.setStyleSheet(f"color: {C['text']}; font-size: 11px;")
            self.profit_val.setText(f"{sign}{profit:,} 원")
            self.profit_val.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: bold;")
        self.qty_val.setText(f"{format_quantity(qty)} 주")
        self.invest_val.setText(f"{invest:,} 원")
        self.eval_val.setText(f"{eval_:,} 원")
        prate_sign = "+" if prate >= 0 else ""
        prate_color = C["red"] if prate >= 0 else C["blue"]
        self.prate_val.setText(f"{prate_sign}{prate:.2f}%")
        self.prate_val.setStyleSheet(f"color: {prate_color}; font-size: 11px; font-weight: bold;")
        if self.is_expanded:
            self.setFixedHeight(self._expanded_height())

    def set_assets_hidden(self, hidden: bool):
        self.assets_hidden = hidden
        # 숨김 진입 시 이미 펼쳐있던 행은 자동으로 접는다.
        if hidden and self.is_expanded:
            self.is_expanded = False
            self.expand_panel.hide()
            self.setFixedHeight(self._compact_height)

    # ── 확장 / 축소 ───────────────────────────────────────────────────────
    def toggle_expand(self):
        self.is_expanded = not self.is_expanded
        if self.is_expanded:
            self.expand_panel.show()
            self.setFixedHeight(self._expanded_height())
        else:
            self.expand_panel.hide()
            self.setFixedHeight(self._compact_height)
        self.expanded_toggled.emit(self.uid)

    # ── 마우스 이벤트 ────────────────────────────────────────────────────
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.assets_hidden:
                return
            self.toggle_expand()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(TRAY_MENU_STYLE)
        metrics = stock_metrics(
            self.data,
            self.current_price or self.data.get("avg_price", 0),
            self.usd_krw_rate,
        )
        buy_label = "💧   물타기" if metrics["profit_rate"] < 0 else "🔥   불타기"
        buy_act  = menu.addAction(buy_label)
        edit_act = menu.addAction("✏️   수정")
        memo_act = menu.addAction("📝   메모")
        del_act  = menu.addAction("🗑️   삭제")
        action = menu.exec(event.globalPos())
        if action == buy_act:
            self.buy_requested.emit(self.uid)
        elif action == edit_act:
            self.edit_requested.emit(self.uid)
        elif action == memo_act:
            self.memo_requested.emit(self.data["code"])
        elif action == del_act:
            self.delete_requested.emit(self.uid)


# ─── 포트폴리오 요약 카드 ───────────────────────────────────────────────────
class PortfolioSummary(QWidget):
    """팝오버 상단의 4지표 카드.
    총 매입금액 / 평가금액 / 평가손익 / 수익률 을 2×2 그리드로 표시."""

    H = 92
    MASK = "•••••"

    clicked = pyqtSignal()   # 카드 클릭 → 자산 숨김 토글
    context_menu_requested = pyqtSignal(QPoint)   # 카드 우클릭 → 트레이와 동일 메뉴(전역 좌표)
    drag_started = pyqtSignal(QPoint)
    drag_moved = pyqtSignal(QPoint)
    drag_finished = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(self.H)
        self.setStyleSheet("background: transparent;")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("클릭하여 자산 정보 숨기기 / 표시")
        self._total_invest: int = 0
        self._total_eval: int = 0
        self._has_data: bool = False
        self._assets_hidden: bool = False
        self._press_global_pos: QPoint | None = None
        self._dragging: bool = False

        grid = QGridLayout(self)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(8)

        self.invest_val = self._make_cell(grid, 0, 0, "총 매입금액")
        self.eval_val   = self._make_cell(grid, 0, 1, "평가금액")
        self.profit_val = self._make_cell(grid, 1, 0, "평가손익", bold=True)
        self.prate_val  = self._make_cell(grid, 1, 1, "수익률",   bold=True)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global_pos = event.globalPosition().toPoint()
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_global_pos is None:
            super().mouseMoveEvent(event)
            return
        pos = event.globalPosition().toPoint()
        if not self._dragging and (pos - self._press_global_pos).manhattanLength() >= 4:
            self._dragging = True
            self.drag_started.emit(self._press_global_pos)
        if self._dragging:
            self.drag_moved.emit(pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press_global_pos is not None:
            if self._dragging:
                self.drag_finished.emit()
            else:
                self.clicked.emit()
            self._press_global_pos = None
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        # 총 자산 카드 우클릭 → 매니저가 트레이와 동일한 메뉴를 커서 위치에 띄운다.
        self.context_menu_requested.emit(event.globalPos())

    def _make_cell(self, grid: QGridLayout, row: int, col: int,
                   key_text: str, bold: bool = False) -> QLabel:
        cell = QVBoxLayout()
        cell.setContentsMargins(0, 0, 0, 0)
        cell.setSpacing(0)

        key_lbl = QLabel(key_text)
        key_lbl.setStyleSheet(f"color: {C['subtext']}; font-size: 10px;")
        cell.addWidget(key_lbl)

        style = f"color: {C['text']}; font-size: 13px;"
        if bold:
            style += " font-weight: bold;"
        val_lbl = QLabel("─")
        val_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 13, QFont.Weight.Bold if bold else QFont.Weight.Normal))
        val_lbl.setStyleSheet(style)
        cell.addWidget(val_lbl)

        grid.addLayout(cell, row, col)
        return val_lbl

    def update_metrics(self, total_invest: int, total_eval: int):
        self._total_invest = total_invest
        self._total_eval   = total_eval
        self._has_data     = True
        self._render()

    def clear_metrics(self):
        self._total_invest = 0
        self._total_eval   = 0
        self._has_data     = False
        self._render()

    def set_assets_hidden(self, hidden: bool):
        self._assets_hidden = hidden
        self._render()

    def _render(self):
        muted = f"color: {C['subtext']}; font-size: 13px; font-weight: bold;"

        if self._assets_hidden:
            mask = self.MASK
            self.invest_val.setText(mask)
            self.eval_val.setText(mask)
            self.profit_val.setText(mask)
            self.profit_val.setStyleSheet(muted)
            self.prate_val.setText(mask)
            self.prate_val.setStyleSheet(muted)
            return

        if not self._has_data:
            self.invest_val.setText("0 원")
            self.eval_val.setText("0 원")
            self.profit_val.setText("─")
            self.profit_val.setStyleSheet(muted)
            self.prate_val.setText("─")
            self.prate_val.setStyleSheet(muted)
            return

        total_invest = self._total_invest
        total_eval   = self._total_eval
        profit = total_eval - total_invest
        prate  = (profit / total_invest * 100.0) if total_invest else 0.0

        if profit > 0:
            color, sign = C['red'], "+"
        elif profit < 0:
            color, sign = C['blue'], ""
        else:
            color, sign = C['subtext'], ""

        self.invest_val.setText(f"{total_invest:,} 원")
        self.eval_val.setText(f"{total_eval:,} 원")
        self.profit_val.setText(f"{sign}{profit:,} 원")
        self.profit_val.setStyleSheet(f"color: {color}; font-size: 13px; font-weight: bold;")
        self.prate_val.setText(f"{sign}{prate:.2f}%")
        self.prate_val.setStyleSheet(f"color: {color}; font-size: 13px; font-weight: bold;")


# ─── 관심종목 행 ─────────────────────────────────────────────────────────────
class WatchRow(QWidget):
    """관심종목 한 행 — 일봉 기준 간소 표시 (손익/평단가/수량 없음).

    종목명 + 현재가 + 전일대비% + 미니 일봉 스파크라인만 보여준다. 보유 행
    (StockRow)과 달리 확장 패널·연장거래 표시가 없다.
    """

    manage_requested = pyqtSignal()   # 우클릭 → 관심종목 관리

    COMPACT_H = 52
    POPUP_SCALE = 6.0            # hover 확대 팝업 배율 (sparkline 크기 기준)
    POPUP_BASE_MONTHS = 3        # 기준 기간(이 기간에서 팝업 가로폭 = sparkline*POPUP_SCALE)
    TRADING_DAYS_PER_MONTH = 21  # 1개월 ≈ 21 거래일 (표시 캔들 수 환산)
    MINI_CANDLES = 30            # 행에 박힌 미니 차트에 표시할 일봉 수
    POPUP_WEEK_BARS  = 40        # 확대 팝업 주봉 표시 개수(고정)
    POPUP_MONTH_BARS = 24        # 확대 팝업 월봉 표시 개수(고정)

    def __init__(self, watch_data: dict, parent=None, ma_settings: dict | None = None,
                 pin_controller=None):
        super().__init__(parent)
        self.data = watch_data
        self.current_price: float = 0
        self._prev_close: float = 0.0
        self._chart_popup: ChartPopup | None = None
        self._pin = pin_controller   # 확대 팝업 고정/hover 조율자 (공유, 매니저가 주입)
        self._raw_daily: list[dict] = []      # 집계 전 일봉 — 팝업에서 봉주기를 바꿀 때 다시 집계
        self._popup_unit: str | None = None   # 고정 팝업에서 D/W/M 로 임시 변경한 주기 (None=기본)
        # 확대 팝업 이동평균선 표시 설정 — 매니저가 넘긴 공유 dict 참조(제자리 갱신).
        self._ma_settings = ma_settings if ma_settings is not None else {
            "ma5": True, "ma20": True, "ma60": True,
        }
        self.setFixedHeight(self.COMPACT_H)
        self._build_ui()
        # 일봉 차트 위 hover → 확대 팝업 (이벤트 필터로 Enter/Leave 감지)
        self.sparkline.installEventFilter(self)

    # ── 일봉 차트 hover 확대 팝업 (기존 캔들 재사용, 네트워크 X) ──────────────
    def eventFilter(self, obj, event):
        if obj is self.sparkline and self._pin is not None:
            if event.type() == QEvent.Type.Enter:
                self._pin.on_enter(self)
            elif event.type() == QEvent.Type.Leave:
                self._pin.on_leave(self)
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        # 행 좌클릭 → 확대 팝업 고정/해제/전환 (우클릭은 contextMenuEvent 가 처리)
        if self._pin is not None and event.button() == Qt.MouseButton.LeftButton:
            self._pin.on_click(self)
            event.accept()
        else:
            super().mousePressEvent(event)

    def contextMenuEvent(self, event):
        # 관심종목 행 우클릭 → 관심종목 관리. 관리 다이얼로그가 목록을 재구성하며 이
        # 행을 파괴할 수 있어, contextMenu 처리 중이 아니라 이벤트 루프로 넘겨 연다.
        menu = QMenu(self)
        menu.setStyleSheet(TRAY_MENU_STYLE)
        manage_act = menu.addAction("⭐   관심종목 관리")
        if menu.exec(event.globalPos()) == manage_act:
            QTimer.singleShot(0, self.manage_requested.emit)

    def _active_ma_periods(self) -> tuple:
        """관리창 체크 상태에 따라 표시할 이동평균 기간들 (예: (5, 20, 60))."""
        s = self._ma_settings or {}
        return tuple(p for p, key in ((5, "ma5"), (20, "ma20"), (60, "ma60")) if s.get(key, True))

    def _popup_months(self) -> int:
        """일봉 확대 차트 조회 기간(3개월~5년). 관리창 설정(공유 dict)을 따른다."""
        s = self._ma_settings or {}
        return max(3, min(60, int(s.get("popup_months", self.POPUP_BASE_MONTHS) or self.POPUP_BASE_MONTHS)))

    def _candle_unit(self) -> str:
        """봉주기 설정(day/week/month). 잘못된 값이면 day."""
        u = (self._ma_settings or {}).get("candle_unit", "day")
        return u if u in ("day", "week", "month") else "day"

    def show_chart_popup(self, pinned: bool = False):
        # 새로 열리거나 고정/hover 가 바뀔 때마다 기본 주기에서 시작한다
        self._popup_unit = None
        self._render_chart_popup(pinned)

    def _on_popup_unit_cycle(self):
        """고정 팝업의 D/W/M 라벨 클릭 → 다음 주기로 다시 그린다 (이 팝업에만 임시 적용).
        show_with → set_candles 가 줌·스크롤도 기본으로 되돌린다."""
        cur = self._popup_unit or self._candle_unit()
        self._popup_unit = {"day": "week", "week": "month", "month": "day"}[cur]
        self._render_chart_popup(pinned=True)

    def _render_chart_popup(self, pinned: bool):
        if self.sparkline.mode != "candle":
            return
        unit = self._popup_unit or self._candle_unit()
        # 보관해 둔 일봉을 해당 주기로 집계 — 새 네트워크 호출은 하지 않는다
        if self._raw_daily:
            candles = aggregate_candles(self._raw_daily, unit)
        else:
            candles = getattr(self.sparkline, "candles", None)
        if not candles:
            return
        # 팝업 폭은 고정. 처음 보이는 봉 수(뷰포트) 밖의 구간은 드래그/휠로 스크롤·줌한다.
        if unit == "day":
            # 일봉: 뷰포트 3개월 + 관리창 '기간'(3개월~5년)까지 스크롤.
            months = self._popup_months()                                   # 3~60
            display_count = self.POPUP_BASE_MONTHS * self.TRADING_DAYS_PER_MONTH   # 3개월 뷰포트
            chart_w = round(self.sparkline.width() * self.POPUP_SCALE)       # 3개월 고정폭
            scroll_limit = max(0, months * self.TRADING_DAYS_PER_MONTH - display_count)
        else:
            # 주/월봉: 고정 개수 뷰포트 + 받아 둔 이력(5년) 전체를 스크롤.
            display_count = self.POPUP_WEEK_BARS if unit == "week" else self.POPUP_MONTH_BARS
            chart_w = round(self.sparkline.width() * self.POPUP_SCALE)
            scroll_limit = max(0, len(candles) - display_count)
        chart_h = round(self.sparkline.height() * self.POPUP_SCALE)
        # 폭이 다르거나 고정/hover 모드(입력 수신 여부)가 바뀌면 새로 만든다.
        if (self._chart_popup is None or self._chart_popup.chart.W != chart_w
                or self._chart_popup.interactive != pinned):
            if self._chart_popup is not None:
                self._chart_popup.hide()
                self._chart_popup.deleteLater()
            self._chart_popup = ChartPopup(chart_w, chart_h, parent=self, interactive=pinned)
            if pinned:
                self._chart_popup.close_requested.connect(self._on_popup_close)
                self._chart_popup.unit_cycle_requested.connect(self._on_popup_unit_cycle)
        s = self._ma_settings or {}
        # '종목명표시'가 켜져 있으면 확대 차트 배경에 깔 종목명을 넘긴다(꺼져 있으면 빈 값).
        show_name = bool(s.get("show_name", True))
        name = display_name(self.data) if show_name else ""
        self._chart_popup.show_with(
            candles, self.sparkline.mapToGlobal(QPoint(0, 0)), self.sparkline.size(),
            ma_periods=self._active_ma_periods(),
            display_count=display_count,
            name=name,
            show_date_axis=bool(s.get("axis_date", False)),
            show_price_axis=bool(s.get("axis_price", False)),
            show_volume=bool(s.get("show_volume", False)),
            candle_unit=unit,
            scroll_limit=scroll_limit,
        )

    def hide_chart_popup(self):
        self._popup_unit = None   # 닫히면 임시 주기 해제 — 다시 열면 기본 주기
        if self._chart_popup is not None:
            self._chart_popup.hide()

    def _on_popup_close(self):
        # 고정 팝업 ✕ 클릭 → 컨트롤러에 해제 요청 (→ hover 재개)
        if self._pin is not None:
            self._pin.on_close(self)

    def _build_ui(self):
        self.setStyleSheet(f"""
            WatchRow {{ background: {C['bg']}; }}
            WatchRow:hover {{ background: {C['surface']}; }}
        """)
        hl = QHBoxLayout(self)
        hl.setContentsMargins(14, 6, 14, 6)
        hl.setSpacing(10)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(1)

        self.name_lbl = QLabel(display_name(self.data))
        self.name_lbl.setFont(QFont(_FONT_FAMILY, 12, QFont.Weight.Medium))
        self.name_lbl.setStyleSheet(f"color: {C['subtext']};")
        info.addWidget(self.name_lbl)

        price_row = QHBoxLayout()
        price_row.setContentsMargins(0, 0, 0, 0)
        price_row.setSpacing(8)
        self.price_lbl = QLabel("─")
        self.price_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 13, QFont.Weight.Bold))
        self.price_lbl.setStyleSheet(f"color: {C['text']};")
        price_row.addWidget(self.price_lbl)
        self.rate_lbl = QLabel("")
        self.rate_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 11))
        self.rate_lbl.setStyleSheet(f"color: {C['subtext']};")
        price_row.addWidget(self.rate_lbl)
        price_row.addStretch()
        info.addLayout(price_row)
        hl.addLayout(info, 1)

        self.sparkline = SparklineWidget(self)
        hl.addWidget(self.sparkline, 0, Qt.AlignmentFlag.AlignVCenter)

    def refresh_name(self):
        self.name_lbl.setText(display_name(self.data))

    def apply_price(self, result: dict):
        self.data["name"] = result["name"]
        self.name_lbl.setText(display_name(self.data))
        self.current_price = result["price"]
        self._prev_close = float(result["price"] - result["change_price"])
        price = result["price"]
        rate = result["change_rate"]
        self.price_lbl.setText(format_watch_price(self.data, price))
        if rate > 0:
            color, sign = C["red"], "▲"
        elif rate < 0:
            color, sign = C["blue"], "▼"
        else:
            color, sign = C["subtext"], "  "
        self.price_lbl.setStyleSheet(f"color: {color}; font-size: 13px; font-weight: bold;")
        self.rate_lbl.setText(f"{sign}{abs(rate):.2f}%")
        self.rate_lbl.setStyleSheet(f"color: {color}; font-size: 11px;")

    def apply_daily(self, candles: list):
        """집계 전 일봉을 받아 보관하고, 기본 봉주기로 집계해 미니 차트에 그린다."""
        self._raw_daily = candles
        self.sparkline.set_candles(aggregate_candles(candles, self._candle_unit()),
                                   display_count=self.MINI_CANDLES)


# ─── 관심 뷰 태그 그룹 헤더 (클릭하면 펼침/접힘) ──────────────────────────────
_WATCH_UNTAGGED_KEY = "__untagged__"


class _WatchTagHeader(QWidget):
    """관심 뷰의 태그 그룹 헤더 — 색 점 + 태그명 + 개수 + 펼침 표시(▸/▾).
    행 전체를 클릭하면 해당 그룹의 관심종목이 아래로 펼쳐지거나 접힌다."""

    HEIGHT = 30
    clicked = pyqtSignal()

    def __init__(self, title: str, color: str, count: int, expanded: bool, parent=None):
        super().__init__(parent)
        self.setObjectName("watchTagHeader")
        self.setFixedHeight(self.HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(f"""
            QWidget#watchTagHeader {{ background: {C['surface']}; }}
            QWidget#watchTagHeader:hover {{ background: {C['surface2']}; }}
        """)
        hl = QHBoxLayout(self)
        hl.setContentsMargins(14, 0, 12, 0)
        hl.setSpacing(8)

        dot = QLabel()
        dot.setFixedSize(9, 9)
        dot.setStyleSheet(f"background: {color}; border-radius: 4px;")
        hl.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)

        name_lbl = QLabel(title)
        name_lbl.setFont(QFont(_FONT_FAMILY, 11, QFont.Weight.Bold))
        name_lbl.setStyleSheet(f"color: {C['text']};")
        hl.addWidget(name_lbl)

        count_lbl = QLabel(f"({count})")
        count_lbl.setFont(QFont(_NUMBER_FONT_FAMILY, 10))
        count_lbl.setStyleSheet(f"color: {C['subtext']};")
        hl.addWidget(count_lbl)
        hl.addStretch()

        self.chev = QLabel("▾" if expanded else "▸")
        self.chev.setStyleSheet(f"color: {C['subtext']}; font-size: 11px;")
        hl.addWidget(self.chev, 0, Qt.AlignmentFlag.AlignVCenter)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()


# ─── 드래그 가능한 뷰 탭 버튼 ────────────────────────────────────────────────
class _ViewTab(QPushButton):
    """보유/관심 뷰 토글 탭. 클릭하면 뷰를 전환하고, 일정 거리 이상 끌면
    드래그로 인식한다 (메인 팝오버에서는 창 밖으로 끌어 '분리', 분리 창에서는
    창 이동에 쓰인다). PortfolioSummary 의 press→threshold→move→release 패턴과
    동일하다."""

    tab_drag_started  = pyqtSignal(str, QPoint)   # view, 누른 글로벌 좌표
    tab_drag_moved    = pyqtSignal(str, QPoint)   # view, 현재 글로벌 좌표
    tab_drag_finished = pyqtSignal(str, QPoint)   # view, 놓은 글로벌 좌표

    DRAG_THRESHOLD = 4

    def __init__(self, text: str, view: str, parent=None):
        super().__init__(text, parent)
        self.view = view
        self._press_global_pos: QPoint | None = None
        self._dragging: bool = False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global_pos = event.globalPosition().toPoint()
            self._dragging = False
            self.setDown(True)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_global_pos is None:
            super().mouseMoveEvent(event)
            return
        pos = event.globalPosition().toPoint()
        if (not self._dragging
                and (pos - self._press_global_pos).manhattanLength() >= self.DRAG_THRESHOLD):
            self._dragging = True
            self.tab_drag_started.emit(self.view, self._press_global_pos)
        if self._dragging:
            self.tab_drag_moved.emit(self.view, pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press_global_pos is not None:
            pos = event.globalPosition().toPoint()
            was_dragging = self._dragging
            self._press_global_pos = None
            self._dragging = False
            if was_dragging:
                self.setDown(False)
                self.tab_drag_finished.emit(self.view, pos)
            else:
                self.click()   # 일반 클릭 → clicked → _set_view
            event.accept()
            return
        super().mouseReleaseEvent(event)


# ─── 창 이동용 드래그 핸들 (탑 바 빈 영역 = 타이틀바 역할) ─────────────────────
class _DragArea(QWidget):
    """탭 토글 행의 빈 영역을 잡고 끌면 창을 이동시키는 핸들.
    탭 버튼(_ViewTab)은 자식이라 자기 영역의 이벤트를 먼저 소비하고, 그 바깥
    빈 공간만 이 위젯이 받는다. PortfolioSummary 와 동일한 드래그 패턴."""

    drag_started  = pyqtSignal(QPoint)
    drag_moved    = pyqtSignal(QPoint)
    drag_finished = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._press_global_pos: QPoint | None = None
        self._dragging: bool = False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global_pos = event.globalPosition().toPoint()
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_global_pos is None:
            super().mouseMoveEvent(event)
            return
        pos = event.globalPosition().toPoint()
        if not self._dragging and (pos - self._press_global_pos).manhattanLength() >= 4:
            self._dragging = True
            self.drag_started.emit(self._press_global_pos)
        if self._dragging:
            self.drag_moved.emit(pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press_global_pos is not None:
            if self._dragging:
                self.drag_finished.emit()
            self._press_global_pos = None
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)


# ─── 토글 버튼 공용 스타일 (시장 필터 / 뷰 탭 / 계좌 선택) ────────────────────
def _apply_toggle_btn_style(btn: QPushButton, active: bool, accent: str | None = None):
    """선택형 작은 버튼의 스타일. accent 를 주면 활성 배경을 그 색으로 칠한다
    (계좌 버튼 — 행 뱃지와 같은 색이라 어느 계좌인지 눈으로 이어진다)."""
    if active:
        bg = accent or C["blue"]
        fg = _contrast_text(bg)
        # 기본 파랑은 기존처럼 살짝 밝아지고, 계좌색은 그대로 둔다 (색이 곧 정체).
        hover = bg if accent else "#b4befe"
    else:
        bg = "transparent"
        fg = C["subtext"]
        hover = C["surface"]
    btn.setStyleSheet(f"""
        QPushButton {{
            background: {bg};
            color: {fg};
            border: none;
            border-radius: 5px;
            padding: 3px 7px;
            font-size: 10px;
            font-weight: bold;
        }}
        QPushButton:hover {{ background: {hover}; }}
    """)


# ─── 계좌 선택 줄 ─────────────────────────────────────────────────────────────
class _AccountHScroll(QScrollArea):
    """계좌 버튼을 담는 가로 스크롤 영역.

    스크롤바를 숨겨 두면 Qt 기본 휠 처리가 가로축을 굴려 주지 않으므로, 세로 휠과
    트랙패드 좌우 스와이프를 모두 가로 스크롤로 직접 받는다.
    """

    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        delta = event.angleDelta().x() or event.angleDelta().y()
        if delta and bar.maximum() > 0:
            bar.setValue(bar.value() - delta)
            event.accept()
            return
        super().wheelEvent(event)


class _AccountBar(QWidget):
    """보유 뷰 맨 위의 계좌 선택 줄 — [전체][계좌1][계좌2]… 한 줄.

    계좌가 늘어도 팝오버 폭(360px)을 넘지 않도록 버튼을 가로 스크롤 영역에 담는다.
    선택은 '전체' 또는 계좌 1개 — 여러 계좌를 동시에 켜는 조합은 상단 요약 숫자가
    무엇의 합인지 흐려져 넣지 않았다.

    계좌가 1개뿐이면 줄 자체를 감춘다 (Popover._account_bar_shown). 계좌를 나눠
    쓰지 않는 사용자에게는 [전체][기본 계좌] 가 아무 정보도 주지 않는다.
    """

    H = 30

    account_selected = pyqtSignal(str)      # 'ALL' 또는 계좌 id
    manage_requested = pyqtSignal(QPoint)   # 우클릭 → 계좌 관리 (전역 좌표)
    drag_started  = pyqtSignal(QPoint)
    drag_moved    = pyqtSignal(QPoint)
    drag_finished = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(self.H)
        self.setStyleSheet("background: transparent;")
        self._accounts: list[dict] = []
        self._selected: str = ACCOUNT_FILTER_ALL
        self.buttons: dict[str, QPushButton] = {}

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = _AccountHScroll(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        # 버튼을 담는 안쪽 위젯은 드래그 핸들이기도 하다 — 버튼 오른쪽 빈 공간을
        # 잡고 끌면 탭 줄과 똑같이 창이 움직인다.
        self._strip = _DragArea()
        self._strip.setStyleSheet("background: transparent;")
        self._strip.drag_started.connect(self.drag_started.emit)
        self._strip.drag_moved.connect(self.drag_moved.emit)
        self._strip.drag_finished.connect(self.drag_finished.emit)
        self._strip_layout = QHBoxLayout(self._strip)
        # 오른쪽 여백은 핀 버튼 자리가 아니라 스크롤 끝 여유 — 핀은 아래 탭 줄에 있다.
        self._strip_layout.setContentsMargins(10, 2, 10, 2)
        self._strip_layout.setSpacing(5)
        self._strip_layout.addStretch()
        self.scroll.setWidget(self._strip)
        outer.addWidget(self.scroll)

    def set_accounts(self, accounts: list[dict], selected: str):
        self._accounts = list(accounts or [])
        self._selected = selected or ACCOUNT_FILTER_ALL
        self._rebuild()

    def set_selected(self, selected: str):
        self._selected = selected or ACCOUNT_FILTER_ALL
        self._restyle()

    def _rebuild(self):
        layout = self._strip_layout
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self.buttons.clear()

        entries = [(ACCOUNT_FILTER_ALL, "전체", None)]
        entries += [(a["id"], a["name"], a["color"]) for a in self._accounts]
        for key, label, color in entries:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("accent", color)
            btn.clicked.connect(lambda _, k=key: self.account_selected.emit(k))
            self.buttons[key] = btn
            layout.addWidget(btn)
        layout.addStretch()
        self._restyle()

    def _restyle(self):
        for key, btn in self.buttons.items():
            active = key == self._selected
            btn.setChecked(active)
            _apply_toggle_btn_style(btn, active, btn.property("accent"))

    def contextMenuEvent(self, event):
        self.manage_requested.emit(event.globalPos())


# ─── 팝오버 메인 ─────────────────────────────────────────────────────────────
class Popover(QWidget):
    """메뉴바 아이콘 아래에 펼쳐지는 팝오버 패널.

    Qt.Tool + WindowStaysOnTopHint. macOS 에서 Qt.Tool 은 NSPanel 로 매핑되어
    앱이 inactive 가 되면 자동 숨김 → 외부 영역 클릭 시 popover 가 닫히는
    원하는 UX 가 자연스럽게 동작한다.
    (참고: 외부클릭 닫힘 직후 트레이 첫 클릭이 macOS 의 "inactive 앱 깨우기"
    동작에 소비되어 한 번 씹히는 현상이 있지만, NSStatusItem 기반 메뉴바 앱의
    표준 동작이라 받아들임. 두 번째 클릭에서 정상 오픈.)
    명시적 닫기 경로:
      - 트레이 아이콘 재클릭 (토글)
      - ESC 키
    """

    W        = 360
    MIN_H    = 420    # 종목이 적어도 시원하게 — 빈 상태에도 안내문이 잘 보이게
    VIEW_ROW_H = 32   # 보유/관심 뷰 토글 행 높이
    RADIUS   = 12
    OUTER_M  = 8      # 카드 바깥 마진 (그림자/여백)
    CONTROLS_H = 34   # 하단 설정(필터/투명도 슬라이더) 행 높이
    RESIZE_MARGIN = 10

    toggle_assets_requested  = pyqtSignal()      # 상단 요약 카드 클릭 → 자산 숨김 토글
    context_menu_requested   = pyqtSignal(QPoint)  # 요약 카드 우클릭 → 트레이와 동일 메뉴(전역 좌표)
    buy_requested            = pyqtSignal(str)   # uid (보유 항목 고유 키)
    edit_requested           = pyqtSignal(str)   # uid
    memo_requested           = pyqtSignal(str)   # code (메모는 계좌 무관)
    delete_requested         = pyqtSignal(str)   # uid
    manage_watch_requested   = pyqtSignal()      # 관심종목 행 우클릭 → 관심종목 관리
    manage_accounts_requested = pyqtSignal(QPoint)  # 계좌 줄 우클릭 → 계좌 관리
    market_filter_changed    = pyqtSignal(str)   # ALL / KR / US
    account_filter_changed   = pyqtSignal(str)   # ALL / 계좌 id
    opacity_changed          = pyqtSignal(float)   # 0.1 ~ 1.0
    height_changed           = pyqtSignal(int)     # px
    position_offset_changed  = pyqtSignal(int, int) # 메뉴바 기준 x/y offset
    pinned_changed           = pyqtSignal(bool)
    closed_by_user           = pyqtSignal()      # ESC 등 사용자 명시적 닫기
    detach_requested         = pyqtSignal(str, QPoint)          # view, drop 글로벌 좌표
    dock_requested           = pyqtSignal()                     # 분리 창 → 다시 합치기
    detached_geometry_changed = pyqtSignal(int, int, int, int)  # x, y, w, h

    OPACITY_MIN = 10   # 슬라이더 정수 단위 (퍼센트).
    OPACITY_MAX = 100

    def __init__(self, parent=None, *, detached: bool = False,
                 hosted_views: list[str] | None = None):
        super().__init__(parent)
        # 역할: 메인 메뉴바 팝오버(detached=False) vs 분리된 독립 창(detached=True).
        # 분리 창은 보유/관심 중 한 뷰만 호스팅하고 자유 이동·도킹 버튼·항상위 토글을
        # 가진다. 메인은 두 뷰를 탭으로 호스팅한다.
        self._detached: bool = bool(detached)
        self._hosted_views: list[str] = (
            [v for v in (hosted_views or []) if v in ("holdings", "watch")]
            or ["holdings", "watch"]
        )
        # 핀(📌)은 메인/분리 모두 기본 해제. 분리 창도 메인 팝오버와 같은 단위로
        # 아이콘 토글·비활성화 숨김을 따르고, 핀을 켜야 비활성화돼도 유지된다.
        self._pinned: bool = False
        self.setWindowFlags(self._window_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # 보유 행은 uid 로, 관심 행은 code 로 건다. 보유는 같은 종목을 여러 계좌가
        # 각자 가질 수 있어 code 가 키가 될 수 없고, 관심은 계좌 개념이 없어 code 로
        # 충분하다. 시세는 시장 데이터라 code 단위로 오므로, 한 번 받은 값을 같은
        # 종목의 모든 보유 행에 뿌리기 위해 code → 행 목록 역인덱스를 함께 둔다.
        self.rows: dict[str, StockRow] = {}
        self._rows_by_code: dict[str, list[StockRow]] = {}
        self.watch_rows: dict[str, WatchRow] = {}
        self.watch_headers: dict[str, _WatchTagHeader] = {}   # 태그 그룹 헤더
        self._stocks: list[dict] = []        # 보유 캐시 (뷰 전환 시 재구성용)
        self._watchlist: list[dict] = []     # 관심 캐시
        self._watch_tags: list[dict] = []    # 관심 태그 레지스트리 (그룹 헤더용)
        # 확대 팝업 이동평균선 설정 — 매니저 watch_ma 공유 dict 참조 (set_watch_ma 로 주입)
        self._watch_ma: dict = {"ma5": True, "ma20": True, "ma60": True}
        self._watch_pin_controller = None   # 확대 팝업 고정/hover 조율자 (매니저가 주입)
        self._watch_expanded: dict[str, bool] = {}   # 태그 그룹 key → 펼침 여부
        self._view: str = self._hosted_views[0]   # "holdings" | "watch"
        self._price_cache: dict[str, dict] = {}    # code → 마지막 apply_price 결과
        self._minute_cache: dict[str, tuple] = {}  # code → (prices, open_price)
        self._daily_cache: dict[str, list] = {}    # code → 일봉 candles
        self._assets_hidden: bool = False
        self._usd_krw_rate: float | None = None
        self._us_return_basis: str = "krw"
        self._market_filter: str = "ALL"
        # 계좌 레지스트리와 현재 선택. 시장 필터와 AND 로 걸린다.
        self._accounts: list[dict] = []
        self._account_filter: str = ACCOUNT_FILTER_ALL
        self._preferred_height: int | None = None
        # self._pinned 은 생성자 상단에서 역할에 맞춰 이미 설정함 (분리=기본 On).
        self._position_offset = QPoint(0, 0)
        # 외부 창 관리 앱(Rectangle 등)이 키보드 단축키로 팝오버를 옮기는 것을
        # 막기 위한 상태. 우리가 의도한 마지막 위치를 기록해 두고, moveEvent 에서
        # 그와 다른 이동(=외부 이동)이면 되돌린다. 크기는 setFixedSize 로 이미
        # NSWindow min==max 가 걸려 외부 리사이즈가 막히므로 위치만 잠그면 된다.
        self._intended_pos: QPoint | None = None
        self._reverting_move: bool = False
        self._last_anchor_pos: QPoint | None = None
        self._last_anchor_width: int = 0
        self._move_start_global_pos: QPoint | None = None
        self._move_start_window_pos: QPoint | None = None
        self._height_resizing: bool = False
        self._resize_start_y: int = 0
        self._resize_start_h: int = 0
        self.setMouseTracking(True)
        self._build_ui()
        # 초기 뷰의 부수효과(요약 카드 표시/숨김 등)를 적용한다. 특히 관심 단독
        # 분리 창은 요약을 숨겨야 하는데 _build_ui 만으로는 적용되지 않는다.
        self._set_view(self._view)

    def _build_ui(self):
        # ── 카드 배경 ────────────────────────────────────────────────────
        self.card = QFrame(self)
        self.card.setObjectName("popover_card")
        self.card.setStyleSheet(f"""
            QFrame#popover_card {{
                background: {C['bg']};
                border: 1px solid {C['border']};
                border-radius: {self.RADIUS}px;
            }}
        """)
        root_outer = QVBoxLayout(self)
        root_outer.setContentsMargins(8, 8, 8, 8)
        root_outer.addWidget(self.card)

        root = QVBoxLayout(self.card)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── 계좌 선택 줄 (보유 뷰 + 계좌 2개 이상일 때만) ─────────────────
        # 탭 줄보다 위에 둔다. 계좌는 "무엇을 보고 있나"를 정하는 가장 바깥 축이라,
        # 그 안에서 보유/관심 탭과 시장 필터가 걸리는 순서가 자연스럽다.
        self.account_bar = _AccountBar(self.card)
        self.account_bar.account_selected.connect(
            lambda a: self._set_account_filter(a, emit=True)
        )
        self.account_bar.manage_requested.connect(self.manage_accounts_requested.emit)
        self.account_bar.drag_started.connect(self._start_position_drag)
        self.account_bar.drag_moved.connect(self._move_position_drag)
        self.account_bar.drag_finished.connect(self._finish_position_drag)
        root.addWidget(self.account_bar)

        # ── 뷰 토글: 보유 / 관심 (호스팅 중인 뷰만 탭으로) ────────────────
        # 탑 바의 빈 영역은 창 이동 핸들(타이틀바 역할) — 탭/요약 외에도 여기를 잡고
        # 끌면 메인/분리 창 모두 이동한다.
        self.view_row = _DragArea(self.card)
        self.view_row.setStyleSheet("background: transparent;")
        self.view_row.setFixedHeight(self.VIEW_ROW_H)
        self.view_row.drag_started.connect(self._start_position_drag)
        self.view_row.drag_moved.connect(self._move_position_drag)
        self.view_row.drag_finished.connect(self._finish_position_drag)
        self._view_row_layout = QHBoxLayout(self.view_row)
        self._view_row_layout.setContentsMargins(10, 6, 10, 2)
        self._view_row_layout.setSpacing(6)
        self.view_buttons: dict[str, _ViewTab] = {}
        self._rebuild_tabs()
        root.addWidget(self.view_row)

        # ── 상단: 포트폴리오 요약 ────────────────────────────────────────
        self.summary = PortfolioSummary(self.card)
        self.summary.clicked.connect(self.toggle_assets_requested.emit)
        self.summary.context_menu_requested.connect(self.context_menu_requested.emit)
        self.summary.drag_started.connect(self._start_position_drag)
        self.summary.drag_moved.connect(self._move_position_drag)
        self.summary.drag_finished.connect(self._finish_position_drag)
        root.addWidget(self.summary)

        self.pin_btn = QPushButton("📌", self.card)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setFixedSize(24, 22)
        self.pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_btn.clicked.connect(self._on_pin_clicked)
        self._sync_pin_button()
        self.pin_btn.raise_()

        # 분리 창 전용: 다시 합치기(도킹) 버튼 — 핀 버튼 왼쪽에 띄운다.
        self.dock_btn: QPushButton | None = None
        if self._detached:
            self.dock_btn = QPushButton("⇤", self.card)
            self.dock_btn.setFixedSize(24, 22)
            self.dock_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.dock_btn.setToolTip("팝오버로 다시 합치기")
            self.dock_btn.clicked.connect(lambda: self.dock_requested.emit())
            self._style_dock_button()
            self.dock_btn.raise_()

        # 두 버튼의 y 는 계좌 줄 유무에 따라 달라진다 (아래에서 한 번에 배치).
        self._sync_account_bar()

        sep1 = QFrame()
        sep1.setFrameShape(QFrame.Shape.HLine)
        sep1.setStyleSheet(f"background: {C['border']}; max-height: 1px; border: none;")
        root.addWidget(sep1)

        # ── 중단: 종목 리스트 (스크롤) ───────────────────────────────────
        self.scroll = QScrollArea(self.card)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setStyleSheet(f"""
            QScrollArea {{ background: {C['bg']}; border: none; }}
            QScrollBar:vertical {{ background: {C['bg']}; width: 8px; }}
            QScrollBar::handle:vertical {{
                background: {C['surface2']}; border-radius: 4px;
            }}
            QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
        """)

        self.rows_container = QWidget()
        self.rows_container.setStyleSheet(f"background: {C['bg']};")
        self.rows_layout = QVBoxLayout(self.rows_container)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(0)
        self.rows_layout.addStretch()   # 종목이 없을 때 빈 공간 차지

        self.empty_lbl = QLabel("종목이 없습니다.\n아래 ➕ 추가 버튼으로 시작하세요.")
        self.empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lbl.setStyleSheet(
            f"color: {C['subtext']}; font-size: 12px; padding: 30px;"
        )
        self.rows_layout.insertWidget(0, self.empty_lbl)

        self.scroll.setWidget(self.rows_container)
        root.addWidget(self.scroll, 1)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"background: {C['border']}; max-height: 1px; border: none;")
        root.addWidget(sep2)

        # ── 설정 바: 투명도 슬라이더 ──────────────────────────────────────
        controls_row = QWidget(self.card)
        controls_row.setStyleSheet("background: transparent;")
        controls_row.setFixedHeight(self.CONTROLS_H)
        ch = QHBoxLayout(controls_row)
        ch.setContentsMargins(14, 7, 14, 7)
        ch.setSpacing(8)

        self.market_filter_buttons: dict[str, QPushButton] = {}
        for text, market in (("전체", "ALL"), ("한국", "KR"), ("미국", "US")):
            btn = self._make_market_filter_btn(text, market)
            ch.addWidget(btn)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setRange(self.OPACITY_MIN, self.OPACITY_MAX)
        self.opacity_slider.setValue(self.OPACITY_MAX)
        self.opacity_slider.setToolTip("팝오버 투명도")
        self.opacity_slider.setStyleSheet(f"""
            QSlider::groove:horizontal {{
                height: 3px;
                background: {C['surface2']};
                border-radius: 1px;
            }}
            QSlider::sub-page:horizontal {{
                background: {C['subtext']};
                border-radius: 1px;
            }}
            QSlider::handle:horizontal {{
                width: 10px;
                height: 10px;
                margin: -4px 0;
                background: {C['text']};
                border-radius: 5px;
            }}
        """)
        self.opacity_slider.valueChanged.connect(self._on_opacity_slider_changed)
        ch.addStretch(1)
        ch.addWidget(self.opacity_slider, 1)

        root.addWidget(controls_row)

    def _on_pin_clicked(self):
        self.set_pinned(self.pin_btn.isChecked())
        self.pinned_changed.emit(self._pinned)

    def _sync_pin_button(self):
        active = self._pinned
        bg = C["blue"] if active else "transparent"
        fg = C["bg"] if active else C["subtext"]
        hover = "#b4befe" if active else C["surface"]
        self.pin_btn.setChecked(active)
        self.pin_btn.setToolTip("상단 고정 해제" if active else "상단 고정")
        self.pin_btn.setStyleSheet(f"""
            QPushButton {{
                background: {bg};
                color: {fg};
                border: none;
                border-radius: 5px;
                font-size: 12px;
                padding: 0;
            }}
            QPushButton:hover {{ background: {hover}; }}
        """)

    def _style_dock_button(self):
        """분리 창의 '다시 합치기' 버튼 스타일 — 핀과 같은 톤의 보조 버튼."""
        if self.dock_btn is None:
            return
        self.dock_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                color: {C['subtext']};
                border: none;
                border-radius: 5px;
                font-size: 14px;
                padding: 0;
            }}
            QPushButton:hover {{ background: {C['surface']}; color: {C['text']}; }}
        """)

    def _window_flags(self):
        """역할/핀 상태에 맞는 윈도우 플래그.

        메인 팝오버: 항상 항상위(StaysOnTop). 핀 켜짐 → Window(앱 비활성에도 유지),
        꺼짐 → Tool(NSPanel, 앱 비활성 시 자동 숨김 = 외부클릭 닫힘 UX).
        분리 창: 항상 Window + 항상위(StaysOnTop) — 표시 중엔 늘 위에 떠 가려지지 않게
        한다. 메뉴바 앱(LSUIElement)이라 Window 라도 Dock 아이콘이 안 생긴다(고정
        팝오버가 이미 증명). 핀은 '앱 비활성 시에도 유지'(매니저가 처리) 의미로만 쓰며
        플래그에는 영향을 주지 않는다."""
        flags = (
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.NoDropShadowWindowHint
        )
        if self._detached:
            flags |= Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint
        else:
            flags |= Qt.WindowType.WindowStaysOnTopHint
            flags |= Qt.WindowType.Window if self._pinned else Qt.WindowType.Tool
        return flags

    def _apply_window_flags(self):
        was_visible = self.isVisible()
        pos = self.pos()
        self.setWindowFlags(self._window_flags())
        self._move_window(pos)
        if was_visible:
            self.show()
            self.raise_()

    def set_pinned(self, pinned: bool):
        self._pinned = bool(pinned)
        self._sync_pin_button()
        # 분리 창은 플래그가 핀과 무관(항상 Window+항상위)하므로 재적용하지 않는다.
        # 핀의 효과(비활성화 시 유지)는 매니저가 처리한다.
        if not self._detached:
            self._apply_window_flags()

    def is_pinned(self) -> bool:
        return self._pinned

    def _make_market_filter_btn(self, text: str, market: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _, m=market: self._set_market_filter(m, emit=True))
        self.market_filter_buttons[market] = btn
        active = market == self._market_filter
        btn.setChecked(active)
        self._apply_market_filter_btn_style(btn, active)
        return btn

    def _apply_market_filter_btn_style(self, btn: QPushButton, active: bool):
        # 시장 필터 / 뷰 탭 / 계좌 버튼이 같은 토글 스타일을 쓴다.
        _apply_toggle_btn_style(btn, active)

    def _set_market_filter(self, market: str, *, emit: bool = False):
        if market not in {"ALL", "KR", "US"}:
            market = "ALL"
        self._market_filter = market
        for key, btn in self.market_filter_buttons.items():
            active = key == market
            btn.setChecked(active)
            self._apply_market_filter_btn_style(btn, active)
        if emit:
            self.market_filter_changed.emit(market)

    def set_market_filter(self, market: str):
        self._set_market_filter(market, emit=False)

    def _matches_market_filter(self, stock: dict) -> bool:
        if self._market_filter == "ALL":
            return True
        market = "US" if is_us_stock(stock) else "KR"
        return market == self._market_filter

    # ── 계좌 선택 ─────────────────────────────────────────────────────────
    def set_accounts(self, accounts: list[dict]):
        """계좌 레지스트리 갱신. 계좌 수에 따라 계좌 줄이 나타나거나 사라진다."""
        self._accounts = list(accounts or [])
        self.account_bar.set_accounts(self._accounts, self._account_filter)
        self._sync_account_bar()
        if self._view == "holdings":
            self._render()
            self._apply_content_height()

    def set_account_filter(self, account_id: str):
        """외부(매니저)에서 선택 상태를 동기화. 시그널은 emit 하지 않는다."""
        self._set_account_filter(account_id, emit=False)

    def _set_account_filter(self, account_id: str, *, emit: bool = False):
        self._account_filter = account_id or ACCOUNT_FILTER_ALL
        self.account_bar.set_selected(self._account_filter)
        if self._view == "holdings":
            self._render()
            self._apply_content_height()
        if emit:
            self.account_filter_changed.emit(self._account_filter)

    def _matches_account_filter(self, stock: dict) -> bool:
        return stock_in_account(stock, self._account_filter)

    def _account_bar_shown(self) -> bool:
        """계좌 줄을 띄울 조건 — 보유 뷰이고 계좌가 2개 이상일 때.

        관심종목은 전 계좌가 공유하므로 계좌와 무관하고, 계좌가 하나뿐이면
        [전체][기본 계좌] 는 아무 정보도 주지 않는 채 세로 공간만 먹는다.
        """
        return self._view == "holdings" and len(self._accounts) > 1

    def _sync_account_bar(self):
        self.account_bar.setVisible(self._account_bar_shown())
        self._sync_float_buttons()

    def _sync_float_buttons(self):
        """핀/도킹 버튼은 레이아웃 밖 절대 좌표라, 계좌 줄이 생기면 그만큼 아래로
        내려 항상 탭 줄과 같은 높이에 오게 한다."""
        top = 9 + (_AccountBar.H if self._account_bar_shown() else 0)
        self.pin_btn.move(self.W - 34, top)
        if self.dock_btn is not None:
            self.dock_btn.move(self.W - 34 - 28, top)

    def _account_of(self, stock: dict) -> dict | None:
        aid = stock.get("account_id")
        return next((a for a in self._accounts if a.get("id") == aid), None)

    # ── 보유 / 관심 뷰 토글 ───────────────────────────────────────────────
    _VIEW_LABELS = (("보유", "holdings"), ("관심", "watch"))

    def _rebuild_tabs(self):
        """호스팅 중인 뷰(_hosted_views)에 맞춰 탭 버튼을 다시 구성한다.
        (도킹 버튼은 _build_ui 에서 핀 옆에 따로 띄운다.)"""
        layout = self._view_row_layout
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                # setParent(None) 으로 즉시 떼어내 잔상(이전 탭이 남아 보이는 것)을 막는다.
                # deleteLater 만으로는 실제 삭제 전까지 화면에 남는다.
                w.setParent(None)
                w.deleteLater()
        self.view_buttons.clear()
        for text, view in self._VIEW_LABELS:
            if view in self._hosted_views:
                layout.addWidget(self._make_view_btn(text, view))
        layout.addStretch()

    def set_hosted_views(self, views: list[str], active: str | None = None):
        """이 창이 호스팅할 뷰 집합을 설정하고 탭을 다시 구성한다.
        active 가 호스팅 집합에 있으면 그 뷰를 활성화하고, 아니면 현재 활성 뷰를
        유지하되 더 이상 호스팅되지 않으면 첫 호스팅 뷰로 전환한다."""
        views = [v for v in ("holdings", "watch") if v in views] or ["holdings"]
        self._hosted_views = views
        self._rebuild_tabs()
        if active in views:
            target = active
        else:
            target = self._view if self._view in views else views[0]
        # 활성 뷰 보정 + 요약 카드 표시/숨김 등 _set_view 부수효과 재적용
        self._set_view(target)

    def _make_view_btn(self, text: str, view: str) -> "_ViewTab":
        btn = _ViewTab(text, view)
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _, v=view: self._set_view(v))
        btn.tab_drag_started.connect(self._on_tab_drag_started)
        btn.tab_drag_moved.connect(self._on_tab_drag_moved)
        btn.tab_drag_finished.connect(self._on_tab_drag_finished)
        self.view_buttons[view] = btn
        active = view == self._view
        btn.setChecked(active)
        self._apply_market_filter_btn_style(btn, active)   # 토글 버튼 스타일 공유
        return btn

    def _set_view(self, view: str):
        if view not in self._hosted_views:
            return
        if view not in {"holdings", "watch"}:
            view = "holdings"
        self._view = view
        for key, btn in self.view_buttons.items():
            active = key == view
            btn.setChecked(active)
            self._apply_market_filter_btn_style(btn, active)
        # 관심 뷰에서는 손익 요약 카드와 계좌 줄을 숨긴다 (관심은 손익·계좌 무관)
        self.summary.setVisible(view == "holdings")
        self._sync_account_bar()
        self._render()
        self._apply_content_height()

    # ── 탭 드래그: 분리(메인 2뷰) / 창 이동(분리 창·단일뷰 메인) ─────────────
    def _tab_drag_is_move(self) -> bool:
        """탭 드래그가 '창 이동'으로 동작해야 하는가.
        분리 창이거나, 메인이 단일 뷰만 호스팅(요약 이동 핸들이 없음)이면 탭이 곧
        이동 핸들이 된다. 메인이 2뷰면 탭 드래그는 '분리' 제스처."""
        return self._detached or len(self._hosted_views) < 2

    def _on_tab_drag_started(self, view: str, press_global_pos: QPoint):
        if self._tab_drag_is_move():
            self._start_position_drag(press_global_pos)
        else:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def _on_tab_drag_moved(self, view: str, global_pos: QPoint):
        if self._tab_drag_is_move():
            self._move_position_drag(global_pos)

    def _on_tab_drag_finished(self, view: str, global_pos: QPoint):
        if self._tab_drag_is_move():
            self._finish_position_drag()
            return
        self.unsetCursor()
        # 메인 2뷰: 탭을 창(프레임) 밖에서 놓으면 분리. (한쪽만 분리 정책 — 마지막 1개
        # 뷰는 분리하지 않아 팝오버가 비지 않게 한다.)
        if not self.frameGeometry().contains(global_pos):
            self.detach_requested.emit(view, global_pos)
        else:
            self._set_view(view)

    # ── 데이터 동기화 ────────────────────────────────────────────────────
    def set_stocks(self, stocks: list[dict]):
        """보유 종목 캐시 갱신. 보유 뷰일 때만 즉시 재구성."""
        self._stocks = stocks
        if self._view == "holdings":
            self._render()

    def set_watchlist(self, items: list[dict]):
        """관심종목 캐시 갱신. 관심 뷰일 때만 즉시 재구성."""
        self._watchlist = items
        if self._view == "watch":
            self._render()

    def set_watch_tags(self, tags: list[dict]):
        """관심 태그 레지스트리 갱신 (그룹 헤더 구성용). 관심 뷰일 때 즉시 재구성."""
        self._watch_tags = tags
        if self._view == "watch":
            self._render()

    def set_watch_ma(self, ma: dict):
        """확대 일봉 팝업 이동평균선 표시 설정 — 매니저의 공유 dict 참조를 보관.
        (dict 를 제자리 갱신하면 다음 hover 부터 새 설정이 반영된다.)"""
        self._watch_ma = ma

    def set_pin_controller(self, controller):
        """확대 팝업 고정/hover 조율자 주입 (모든 관심 행이 공유)."""
        self._watch_pin_controller = controller

    def hideEvent(self, event):
        # 팝오버가 숨겨지면 고정된 확대 팝업도 함께 해제한다 (맥: 다시 열 때 핀 잔존 방지).
        if self._watch_pin_controller is not None:
            self._watch_pin_controller.dismiss()
        super().hideEvent(event)

    def _compute_watch_groups(self, visible_items: list[dict]) -> list[dict]:
        """visible 관심종목을 태그 등록 순서로 그룹화. 멤버가 있는 태그만,
        마지막에 '태그 없음' 그룹 (Windows manager._compute_watch_groups 와 동일 규칙)."""
        tag_ids = {t["id"] for t in self._watch_tags}
        members: dict[str, list] = {t["id"]: [] for t in self._watch_tags}
        members[_WATCH_UNTAGGED_KEY] = []
        for item in visible_items:
            tag = item.get("tag") or ""
            key = tag if tag in tag_ids else _WATCH_UNTAGGED_KEY
            members[key].append(item)
        groups: list[dict] = []
        for t in self._watch_tags:
            if members[t["id"]]:
                groups.append({"key": t["id"], "title": t["name"],
                               "color": t["color"], "members": members[t["id"]]})
        if members[_WATCH_UNTAGGED_KEY]:
            groups.append({"key": _WATCH_UNTAGGED_KEY, "title": "태그 없음",
                           "color": C["surface2"], "members": members[_WATCH_UNTAGGED_KEY]})
        return groups

    def _toggle_watch_group(self, key: str):
        """태그 그룹 헤더 클릭 — 펼침/접힘 토글 후 재구성하고 팝오버 높이를 다시 맞춘다."""
        self._watch_expanded[key] = not self._watch_expanded.get(key, False)
        self._render()
        self._apply_content_height()

    def _clear_all_rows(self):
        for row in list(self.rows.values()) + list(self.watch_rows.values()):
            self.rows_layout.removeWidget(row)
            row.deleteLater()
        for h in self.watch_headers.values():
            self.rows_layout.removeWidget(h)
            h.deleteLater()
        self.rows.clear()
        self._rows_by_code.clear()
        self.watch_rows.clear()
        self.watch_headers.clear()

    def _render(self):
        """현재 뷰(_view)에 맞는 행으로 리스트를 재구성."""
        self._clear_all_rows()
        if self._view == "holdings":
            self._render_holdings()
        else:
            self._render_watch()

    def _render_holdings(self):
        visible_stocks = [
            s for s in self._stocks
            if not s.get("hidden", False)
            and self._matches_market_filter(s)
            and self._matches_account_filter(s)
        ]
        if not visible_stocks:
            self.empty_lbl.setText(self._empty_holdings_text())
            self.empty_lbl.show()
            return
        self.empty_lbl.hide()
        # 뱃지는 '전체'를 볼 때만 — 특정 계좌를 보는 중이면 전 행이 같은 계좌다.
        show_badge = self._account_bar_shown() and self._account_filter == ACCOUNT_FILTER_ALL
        for s in visible_stocks:
            row = StockRow(s)
            if show_badge:
                row.set_account_badge(self._account_of(s))
            row.assets_hidden = self._assets_hidden
            row.us_return_basis = self._us_return_basis
            row.set_usd_krw_rate(self._usd_krw_rate)
            row.buy_requested.connect(self.buy_requested.emit)
            row.edit_requested.connect(self.edit_requested.emit)
            row.memo_requested.connect(self.memo_requested.emit)
            row.delete_requested.connect(self.delete_requested.emit)
            row.expanded_toggled.connect(self._on_row_expanded)
            self.rows[row.uid] = row
            self._rows_by_code.setdefault(s["code"], []).append(row)
            self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)
            self._apply_cached(s["code"], row)

    def _empty_holdings_text(self) -> str:
        """빈 목록 안내. 특정 계좌를 보는 중이면 '어느 계좌가 비었는지'까지 말해
        준다 — 그냥 '종목이 없습니다' 면 종목을 다 잃은 줄 알 수 있다."""
        if self._account_filter != ACCOUNT_FILTER_ALL:
            account = next(
                (a for a in self._accounts if a.get("id") == self._account_filter), None
            )
            if account:
                return f"'{account['name']}' 계좌에 종목이 없습니다.\n메뉴 → 종목 추가 로 담아보세요."
        return "종목이 없습니다.\n메뉴 → 종목 추가 로 시작하세요."

    def _render_watch(self):
        visible_items = [
            w for w in self._watchlist
            if not w.get("hidden", False) and self._matches_market_filter(w)
        ]
        if not visible_items:
            self.empty_lbl.setText("관심종목이 없습니다.\n메뉴 → 관심종목 추가 로 시작하세요.")
            self.empty_lbl.show()
            return
        self.empty_lbl.hide()
        # 태그별 그룹: 헤더(클릭 시 펼침/접힘) + 펼친 그룹의 관심 행들
        for g in self._compute_watch_groups(visible_items):
            key = g["key"]
            expanded = self._watch_expanded.get(key, False)
            header = _WatchTagHeader(g["title"], g["color"], len(g["members"]), expanded)
            header.clicked.connect(lambda k=key: self._toggle_watch_group(k))
            self.watch_headers[key] = header
            self.rows_layout.insertWidget(self.rows_layout.count() - 1, header)
            if not expanded:
                continue
            for w in g["members"]:
                row = WatchRow(w, ma_settings=self._watch_ma,
                               pin_controller=self._watch_pin_controller)
                row.manage_requested.connect(self.manage_watch_requested.emit)
                self.watch_rows[w["code"]] = row
                self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)
                self._apply_cached(w["code"], row)

    def _apply_cached(self, code: str, row):
        """뷰 전환/재구성 직후 캐시된 마지막 시세를 새 행에 즉시 반영해
        '─' 깜빡임을 막는다 (다음 폴링 전까지의 공백 메움)."""
        result = self._price_cache.get(code)
        if result:
            row.apply_price(result)
        if hasattr(row, "apply_minute") and code in self._minute_cache:
            prices, open_price = self._minute_cache[code]
            row.apply_minute(prices, open_price)
        elif code in self._daily_cache:
            row.apply_daily(self._daily_cache[code])

    def update_summary(self, total_invest: int, total_eval: int):
        if total_invest == 0 and total_eval == 0:
            self.summary.clear_metrics()
        else:
            self.summary.update_metrics(total_invest, total_eval)

    # 시세 갱신은 code 단위로 들어온다. 같은 종목을 여러 계좌가 보유하면 행이
    # 여러 개이므로 역인덱스로 전부에 뿌린다 (폴러는 여전히 code 당 1개).
    def update_stock_price(self, code: str, result: dict):
        self._price_cache[code] = result
        for row in self._rows_by_code.get(code, ()):
            row.apply_price(result)

    def set_usd_krw_rate(self, rate: float | None):
        self._usd_krw_rate = rate
        for row in self.rows.values():
            row.set_usd_krw_rate(rate)

    def set_us_return_basis(self, basis: str):
        self._us_return_basis = "usd" if basis == "usd" else "krw"
        for row in self.rows.values():
            row.set_us_return_basis(self._us_return_basis)

    def refresh_names(self):
        for row in list(self.rows.values()) + list(self.watch_rows.values()):
            row.refresh_name()

    def update_stock_minute(self, code: str, prices: list, open_price: float):
        self._minute_cache[code] = (prices, open_price)
        for row in self._rows_by_code.get(code, ()):
            row.apply_minute(prices, open_price)

    def update_stock_daily(self, code: str, candles: list):
        self._daily_cache[code] = candles
        for row in self._rows_by_code.get(code, ()):
            row.apply_daily(candles)

    # ── 관심종목 시세 (일봉 기준) ─────────────────────────────────────────
    def update_watch_price(self, code: str, result: dict):
        self._price_cache[code] = result
        row = self.watch_rows.get(code)
        if row:
            row.apply_price(result)

    def update_watch_daily(self, code: str, candles: list):
        self._daily_cache[code] = candles
        row = self.watch_rows.get(code)
        if row:
            row.apply_daily(candles)

    # ── 행 확장 시 자동 스크롤 ────────────────────────────────────────────
    def _on_row_expanded(self, uid: str):
        """종목 행이 펼쳐지면 펼친 내용이 스크롤 영역 아래로 잘리지 않도록
        해당 행 전체가 보이는 위치까지 자동 스크롤한다 (접을 때는 무시)."""
        row = self.rows.get(uid)
        if row is None or not row.is_expanded:
            return
        # 늘어난 행 높이가 레이아웃에 반영된 다음에 스크롤해야 위치가 맞다.
        QTimer.singleShot(0, lambda: self._ensure_row_visible(uid))

    def _ensure_row_visible(self, uid: str):
        row = self.rows.get(uid)
        if row is None or not row.is_expanded:
            return
        self.scroll.ensureWidgetVisible(row, 0, 8)

    # ── 위치/표시 ────────────────────────────────────────────────────────
    def _calc_content_height(self) -> int:
        """현재 종목 수/확장 상태에 맞춘 컨텐츠 영역 높이 계산.
        스크롤이 필요한 경우 현재 모니터 높이 안에서 잘리고 스크롤바가 뜬다."""
        if self._view == "holdings":
            rows_h = sum(r.height() for r in self.rows.values()) if self.rows else 120
        else:
            # 관심: 태그 그룹 헤더 + 펼친 그룹의 행들
            rows_h = (sum(h.height() for h in self.watch_headers.values())
                      + sum(r.height() for r in self.watch_rows.values()))
            if not self.watch_headers and not self.watch_rows:
                rows_h = 120   # empty_lbl 안내 영역
        # 관심 뷰에서는 손익 요약 카드를 숨기므로 높이에서 제외
        summary_h = PortfolioSummary.H if self._view == "holdings" else 0
        # 계좌 줄은 보유 뷰 + 계좌 2개 이상일 때만 자리를 차지한다
        account_h = _AccountBar.H if self._account_bar_shown() else 0

        # (계좌 줄) + 뷰 토글 + (요약) + 구분선 2개 + 종목 영역 + 설정 바
        # + 카드 위/아래 outer margin (각각 OUTER_M)
        return (
            account_h + self.VIEW_ROW_H + summary_h + 1 + rows_h + 1
            + self.CONTROLS_H
            + self.OUTER_M * 2
        )

    def _apply_content_height(self):
        """뷰 전환 등으로 컨텐츠 높이가 바뀌었을 때 열려 있는 팝오버를 자동 높이로
        다시 맞춘다. 사용자가 수동으로 높이를 고정(_preferred_height)했으면 둔다."""
        if self._preferred_height is not None or not self.isVisible():
            return
        self.setFixedHeight(self._clamp_height(self._calc_content_height()))

    # ── 자산 정보 숨김 ────────────────────────────────────────────────────
    def set_assets_hidden(self, hidden: bool):
        """자산 표시/숨김 상태 적용. 시그널은 emit 하지 않는다.
        토글은 매니저가 중앙에서 처리하며 (메뉴 / 상단 카드 클릭) 이 메서드로 반영한다."""
        if self._assets_hidden == hidden:
            return
        self._assets_hidden = hidden
        self.summary.set_assets_hidden(hidden)
        for row in self.rows.values():
            row.set_assets_hidden(hidden)

    # ── 투명도 ────────────────────────────────────────────────────────────
    def set_opacity(self, value: float):
        """외부(매니저)에서 초기값 동기화. 시그널은 emit 하지 않는다."""
        pct = max(self.OPACITY_MIN, min(self.OPACITY_MAX, int(round(value * 100))))
        self.opacity_slider.blockSignals(True)
        self.opacity_slider.setValue(pct)
        self.opacity_slider.blockSignals(False)
        self.setWindowOpacity(pct / 100.0)

    def _on_opacity_slider_changed(self, pct: int):
        opacity = pct / 100.0
        self.setWindowOpacity(opacity)
        self.opacity_changed.emit(opacity)

    def set_preferred_height(self, height: int | None):
        """외부(매니저)에서 초기 높이 설정을 동기화. None 이면 자동 높이."""
        if height is None:
            self._preferred_height = None
            return
        self._preferred_height = self._clamp_height(int(height))
        if self.isVisible():
            self.setFixedHeight(self._preferred_height)

    def set_position_offset(self, offset: list | tuple | None):
        """메뉴바 기본 위치에서 사용자가 드래그한 상대 offset 을 적용한다."""
        if isinstance(offset, (list, tuple)) and len(offset) == 2:
            try:
                self._position_offset = QPoint(int(offset[0]), int(offset[1]))
                return
            except (TypeError, ValueError):
                pass
        self._position_offset = QPoint(0, 0)

    def _base_pos_for_anchor(
        self,
        anchor_global_pos: QPoint,
        anchor_width: int,
        target_w: int,
        target_h: int,
        screen: QScreen | None = None,
    ) -> QPoint:
        screen = screen or QApplication.screenAt(anchor_global_pos) or QApplication.primaryScreen()
        sg = screen.availableGeometry()
        x = anchor_global_pos.x() + anchor_width // 2 - target_w // 2
        y = anchor_global_pos.y() + 10
        x = max(sg.x() + 4, min(x, sg.x() + sg.width() - target_w - 4))
        y = max(sg.y() + 4, min(y, sg.y() + sg.height() - target_h - 4))
        return QPoint(x, y)

    def _clamp_position(self, pos: QPoint, preferred_screen: QScreen | None = None) -> QPoint:
        """좌표가 화면 밖으로 나가지 않게 보정한다.
        멀티 모니터 대응: 대상 좌표(pos)가 위치한 모니터를 찾아 그 화면 경계로 가둔다.
        만약 어느 모니터에도 걸쳐있지 않다면(모니터 연결 해제 등) 기본 screen 가이드를 따른다.
        """
        # 1. 대상 좌표가 현재 어느 스크린에 있는지 확인
        target_screen = QApplication.screenAt(pos)
        
        # 2. 해당 좌표에 스크린이 있다면 그 스크린의 경계를 사용, 없다면 전달받은 가이드나 주 모니터 사용
        screen = target_screen or preferred_screen or QApplication.primaryScreen()
        sg = screen.availableGeometry()

        x = max(sg.x() + 4, min(pos.x(), sg.x() + sg.width() - self.width() - 4))
        y = max(sg.y() + 4, min(pos.y(), sg.y() + sg.height() - self.height() - 4))
        return QPoint(x, y)

    def show_below(self, anchor_global_pos: QPoint, anchor_width: int = 0):
        """anchor_global_pos 아래에 팝오버를 표시. 화면 우상단 메뉴바 아이콘 기준."""
        target_w = self.W + self.OUTER_M * 2
        screen = QApplication.screenAt(anchor_global_pos) or QApplication.primaryScreen()
        max_h = self._max_height_for_screen(screen)
        content_h = self._calc_content_height()
        auto_h = max(self.MIN_H, min(content_h, max_h))
        target_h = self._clamp_height(self._preferred_height or auto_h, screen)

        self.setFixedSize(target_w, target_h)
        self._last_anchor_pos = QPoint(anchor_global_pos)
        self._last_anchor_width = int(anchor_width)

        # 메뉴바 아이콘 가운데 아래로 떨어뜨림 (Qt 트레이는 geometry 가 비어있는 경우가
        # 있어 anchor 좌표 기준으로 보정). 메뉴바와 살짝 떨어뜨리기 위해 10px 갭.
        base_pos = self._base_pos_for_anchor(anchor_global_pos, anchor_width, target_w, target_h, screen)
        target_pos = self._clamp_position(base_pos + self._position_offset, screen)

        self._move_window(target_pos)
        if not self.isVisible():
            self.show()
            # macOS Qt bug workaround: top-level 윈도우(특히 Qt.Window)는 show() 이후에
            # 다시 move()를 해줘야 저장된 위치에 정확히 박히는 경우가 있음.
            self._move_window(target_pos)
        else:
            self.raise_()
            self.activateWindow()

        self.pin_btn.raise_()

    def show_at(self, pos: QPoint):
        """분리 창을 지정한 절대 좌표(좌상단)에 표시한다 — 메뉴바 앵커 수학 없음."""
        target_w = self.W + self.OUTER_M * 2
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        max_h = self._max_height_for_screen(screen)
        content_h = self._calc_content_height()
        auto_h = max(self.MIN_H, min(content_h, max_h))
        target_h = self._clamp_height(self._preferred_height or auto_h, screen)

        self.setFixedSize(target_w, target_h)
        target_pos = self._clamp_position(pos, screen)
        self._move_window(target_pos)
        if not self.isVisible():
            self.show()
            self._move_window(target_pos)   # macOS show 후 재배치 워크어라운드
        else:
            self.raise_()
        self.pin_btn.raise_()
        if self.dock_btn is not None:
            self.dock_btn.raise_()

    def _move_window(self, pos: QPoint):
        """창을 옮기는 단일 통로. 의도한 위치를 기록해 둔다.
        우리 코드(show_below / 마우스 드래그 / 플래그 전환)의 모든 이동은 이
        메서드를 거치므로, moveEvent 에서 이 값과 다른 이동은 외부(Rectangle 등)
        가 일으킨 것으로 보고 되돌릴 수 있다."""
        self._intended_pos = QPoint(pos)
        self.move(pos)

    def _start_position_drag(self, global_pos: QPoint):
        self._move_start_global_pos = QPoint(global_pos)
        self._move_start_window_pos = self.pos()
        self.setCursor(Qt.CursorShape.SizeAllCursor)

    def _move_position_drag(self, global_pos: QPoint):
        if self._move_start_global_pos is None or self._move_start_window_pos is None:
            return
        delta = global_pos - self._move_start_global_pos
        self._move_window(self._clamp_position(self._move_start_window_pos + delta))

    def _finish_position_drag(self):
        self.unsetCursor()
        self._move_start_global_pos = None
        self._move_start_window_pos = None
        if self._detached:
            # 분리 창은 앵커가 없으므로 절대 좌표/크기를 그대로 저장한다.
            self.detached_geometry_changed.emit(
                self.x(), self.y(), self.width(), self.height()
            )
            return
        if self._last_anchor_pos is None:
            return
        base_pos = self._base_pos_for_anchor(
            self._last_anchor_pos,
            self._last_anchor_width,
            self.width(),
            self.height(),
        )
        self._position_offset = self.pos() - base_pos
        self.position_offset_changed.emit(self._position_offset.x(), self._position_offset.y())

    def _max_height_for_screen(self, screen: QScreen | None = None) -> int:
        screen = screen or QApplication.screenAt(self.frameGeometry().center())
        screen = screen or QApplication.primaryScreen()
        return max(self.MIN_H, screen.availableGeometry().height())

    def _clamp_height(self, height: int, screen: QScreen | None = None) -> int:
        return max(self.MIN_H, min(int(height), self._max_height_for_screen(screen)))

    def _in_height_resize_zone(self, pos) -> bool:
        return self.height() - self.RESIZE_MARGIN <= int(pos.y()) <= self.height()

    def mousePressEvent(self, event):
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._in_height_resize_zone(event.position())
        ):
            self._height_resizing = True
            self._resize_start_y = int(event.globalPosition().y())
            self._resize_start_h = self.height()
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._height_resizing:
            delta = int(event.globalPosition().y()) - self._resize_start_y
            height = self._clamp_height(self._resize_start_h + delta)
            self._preferred_height = height
            self.setFixedHeight(height)
            event.accept()
            return
        if self._in_height_resize_zone(event.position()):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._height_resizing and event.button() == Qt.MouseButton.LeftButton:
            self._height_resizing = False
            self.unsetCursor()
            self.height_changed.emit(self.height())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        if not self._height_resizing:
            self.unsetCursor()
        super().leaveEvent(event)

    def moveEvent(self, event):
        """Rectangle 같은 창 관리 앱이 control+option+방향키 등으로 팝오버를
        옮기는 것을 막는다. 우리(show_below / 드래그)의 이동은 _move_window 로
        _intended_pos 를 먼저 갱신하므로 현재 위치와 일치 → 통과. 그 외(=외부
        이동)는 마지막 의도 위치로 되돌려, 팝오버 이동을 마우스 드래그로만
        제한한다."""
        super().moveEvent(event)
        if self._detached:
            return   # 분리 창은 자유 이동 허용 (외부 이동 되돌리기 없음)
        if self._move_start_window_pos is not None:
            return   # 사용자가 드래그로 이동 중 — 우리 이동을 되돌리지 않는다
        if self._intended_pos is None or self._reverting_move:
            return
        if self.pos() != self._intended_pos:
            self._reverting_move = True
            self.move(self._intended_pos)
            self._reverting_move = False

    # ── 키보드 ────────────────────────────────────────────────────────────
    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self._detached:
                # 분리 창은 ESC 로 닫히거나 합쳐지지 않는다. 합치기는 '⇤ 합치기'
                # 버튼으로만 한다 (실수로 합쳐지는 것 방지).
                return
            self.closed_by_user.emit()
            self.hide()
            return
        super().keyPressEvent(event)
