"""화면에 떠있는 단일 종목 위젯."""

from PyQt6.QtWidgets import (
    QWidget, QFrame, QLabel, QHBoxLayout, QVBoxLayout, QMenu, QApplication,
    QPushButton,
)
from PyQt6.QtCore import Qt, QTimer, QPoint, QRectF, QSize, QEvent, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QCursor, QPainter, QPainterPath
from datetime import datetime

from ..core.api import (
    fetch_stock, fetch_minute_chart, fetch_daily_chart,
    fetch_us_stock, fetch_us_minute_chart, fetch_us_daily_chart,
    fetch_watch_quote,
)
from ..core.watch_daily import get_watch_daily
from ..core.portfolio import is_us_stock, format_watch_price, stock_metrics, display_name
from .theme import C, TRAY_MENU_STYLE
from .win_chrome import disable_win11_dwm_chrome
from .chart_widget import SparklineWidget, ChartPopup, aggregate_candles
from .manage_dialog import StockDialog


class _AccountBar(QWidget):
    """카드 좌측의 계좌색 알약 — '전체' 보기에서 어느 계좌 것인지 구분한다.

    위젯이 작아(높이 58px) 맥 팝오버처럼 계좌명 뱃지를 넣을 자리가 없다. 종목명
    좌마진(14px) 안쪽에 얇은 색 막대만 세워 자리를 뺏지 않는다.
    """

    WIDTH   = 3    # 더 두꺼우면 종목명과 붙어 보인다 (여백 14 - 6 - 3 = 5px)
    X       = 6
    V_INSET = 9    # 위아래로 이만큼 들여 카드 모서리와 겹치지 않게 한다

    def __init__(self, parent):
        super().__init__(parent)
        self._color: str = ""
        # 카드 위에 얹히지만 클릭/드래그는 위젯 본체가 그대로 받아야 한다.
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()

    def set_color(self, color: str | None):
        color = color or ""
        if color == self._color:
            return
        self._color = color
        self.setVisible(bool(color))
        self.update()

    def sync_geometry(self, compact_h: int):
        """compact 영역 높이에 맞춘다 — 펼쳐도 막대는 종목 줄에만 붙어 있다."""
        self.setGeometry(self.X, self.V_INSET, self.WIDTH,
                         max(0, compact_h - self.V_INSET * 2))

    def paintEvent(self, _event):
        if not self._color:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), self.WIDTH / 2, self.WIDTH / 2)
        p.fillPath(path, QColor(self._color))
        p.end()


def format_quantity(value) -> str:
    try:
        qty = float(value)
    except (TypeError, ValueError):
        qty = 0.0
    text = f"{qty:,.3f}".rstrip("0").rstrip(".")
    return text or "0"


# ─── 개별 주식 위젯 ───────────────────────────────────────────────────────────
class StockWidget(QWidget):
    """화면에 떠있는 하나의 주식 위젯"""

    # 보유 항목의 키는 code 가 아니라 uid 다 — 계좌가 다르면 같은 종목을 각자
    # 보유할 수 있어, code 로 보내면 어느 보유분인지 결정할 수 없다.
    # 메모만은 종목에 붙는 것이라 예외적으로 code 를 보낸다.
    deleted        = pyqtSignal(str)   # uid 전달
    edited         = pyqtSignal(str)   # uid — 수정 완료 후 저장 요청
    buy_requested  = pyqtSignal(str)   # uid — 추가 매수 예상/확정 요청
    memo_requested = pyqtSignal(str)   # code — 종목별 메모 팝업 요청
    price_updated  = pyqtSignal(str)   # uid — 현재가 갱신 시 (마스터 위젯 재집계용)
    layout_changed = pyqtSignal(str)   # uid — compact 높이 변경 시 재정렬 요청
    # 폴러 위젯이 실제로 받아온 원본 — 매니저가 같은 종목의 다른 계좌 위젯에 중계한다.
    # 시세는 시장 데이터라 계좌와 무관하므로 키는 uid 가 아니라 code 다.
    price_fetched  = pyqtSignal(str, object)   # code, 시세 result
    chart_fetched  = pyqtSignal(str, object)   # code, (kind, payload) 또는 None
    # 묶어 옮기기 — 매니저가 선택 상태를 들고 있고, 여기서는 조작만 알린다.
    # 묶음 해제 조건(밖을 누름 · Esc)은 위젯이 판단하지 않는다. 위젯이 각자
    # top-level 창이고 자식이 많아 놓치는 경로가 생기므로 매니저가 앱 전역
    # 이벤트 필터로 한 곳에서 처리한다.
    dragged        = pyqtSignal(str, QPoint)   # uid, 이번 이동량 (묶인 위젯도 같이 옮김)
    drag_finished  = pyqtSignal(str)           # uid — 드래그 끝 (위치 저장)

    MIN_W      = 240    # 기본(최소) 가로폭
    COMPACT_H  = 58     # 축소 높이 (2줄 레이아웃, 압축)
    EXTENDED_COMPACT_H = 72
    EXPAND_H_KR = 214
    EXPAND_H_US = 268
    EXPAND_H   = EXPAND_H_KR
    RADIUS     = 13     # 모서리 반지름

    def __init__(self, stock_data: dict, width: int | None = None, stagger_idx: int = 0):
        super().__init__()
        self.data = stock_data          # code, uid, account_id, name, avg_price, quantity, pos
        self.current_price: float = 0
        self.usd_krw_rate: float | None = None
        self.us_return_basis: str = "krw"   # 미국 주식 수익률 표시 기준 (krw|usd)
        self.is_expanded: bool = False
        self._drag_pos = None
        self._press_pos = None    # 좌클릭 시작 위치 (드래그/클릭 구분용)
        self._moved: bool = False # 일정 거리 이상 움직였는지
        self._stagger_idx = stagger_idx   # 동시 호출 분산용 인덱스
        # 시세 폴링은 code 당 1개만 돈다. 같은 종목을 여러 계좌가 보유해도 HTTP 호출은
        # 늘지 않고, 받아온 값은 매니저가 나머지 위젯에 중계한다. 매니저가
        # set_polling(False) 로 꺼 둔 위젯은 타이머를 아예 돌리지 않는다.
        self._polling: bool = True
        self._fetch_started: bool = False
        # 우클릭 → 수정 창의 계좌 선택 행에 쓸 계좌 목록. 매니저가 넣어 준다.
        self._accounts: list[dict] = []
        self._selected: bool = False   # '위젯 묶어 옮기기' 로 묶인 상태
        # 수정 창에서 계좌를 옮기기 직전의 소속. 매니저가 "같은 계좌에 같은 종목이
        # 겹쳤는지"를 판단하고, 사용자가 합치기를 취소하면 여기로 되돌린다.
        self.prev_account_id: str = ""
        self._compact_height = self.COMPACT_H

        # 외부에서 통일 너비를 받지 않으면 종목명 기준 자체 계산
        name = display_name(self.data)
        self.W = width if width else self.calc_width_for_name(name)

        # 종목 타입(국내/미국)에 따라 확장 높이 결정 — 첫 fetch 전에 펼쳐도 패널 높이가 맞도록
        self.EXPAND_H = self.EXPAND_H_US if is_us_stock(self.data) else self.EXPAND_H_KR

        # 5초 자동 축소 타이머
        self.collapse_timer = QTimer(singleShot=True)
        self.collapse_timer.timeout.connect(self.collapse)

        # 가격은 5초마다, sparkline은 60초마다 갱신
        # (분봉 데이터는 1분 단위 생성이라 더 자주 호출해도 같은 데이터)
        self._prev_close: float = 0.0

        self.refresh_timer = QTimer()
        self.refresh_timer.timeout.connect(self._fetch_price)

        self.chart_timer = QTimer()
        self.chart_timer.timeout.connect(self._fetch_chart)

        self._build_ui()

        # 타이머/첫 fetch를 stagger 인덱스만큼 지연시켜 시작.
        # 여러 위젯이 거의 같은 시점에 동시 HTTP 호출하지 않도록 분산.
        STAGGER_MS = 600   # 위젯당 약 0.6초 간격
        delay = self._stagger_idx * STAGGER_MS
        QTimer.singleShot(delay, self._start_fetching)

    @property
    def uid(self) -> str:
        """이 위젯이 대표하는 보유 항목의 키. 매니저의 widgets dict 키와 같다."""
        return self.data.get("uid", "")

    def _start_fetching(self):
        """타이머 가동 + 즉시 1회 fetch (stagger 지연 후 호출)."""
        self._fetch_started = True
        if not self._polling:
            return          # 이 종목은 다른 위젯이 폴링 중 — 값은 중계로 받는다
        self.refresh_timer.start(5_000)
        self.chart_timer.start(60_000)
        self._fetch_price()
        self._fetch_chart()

    def set_polling(self, enabled: bool):
        """이 위젯이 해당 종목의 폴러인지 지정한다 (매니저가 code 당 1개만 켠다).

        꺼지면 타이머를 멈추고, 켜지면(폴러가 삭제돼 승계받은 경우) 즉시 다시 돈다.
        stagger 지연 중이라면 _start_fetching 이 이 플래그를 보고 알아서 판단한다."""
        enabled = bool(enabled)
        if enabled == self._polling:
            return
        self._polling = enabled
        if not enabled:
            self.refresh_timer.stop()
            self.chart_timer.stop()
        elif self._fetch_started:
            self._start_fetching()

    @property
    def is_polling(self) -> bool:
        return self._polling

    def showEvent(self, event):
        super().showEvent(event)
        # 카드 모서리 바깥에 Win11 이 그리는 회색 테두리를 막는다. 투명도 잠금
        # (setWindowFlag) 으로 윈도우가 재생성되면 되살아나므로 매번 적용.
        disable_win11_dwm_chrome(int(self.winId()))

    def closeEvent(self, event):
        """닫힌 위젯의 타이머를 멈춘다.

        삭제된 종목의 위젯이 계속 살아 있으면(참조가 어디든 남아 있으면) 타이머가
        그대로 돌아 없는 종목의 HTTP 호출이 남는다."""
        self._polling = False
        self.refresh_timer.stop()
        self.chart_timer.stop()
        self.collapse_timer.stop()
        super().closeEvent(event)

    # ── 종목명에 맞춰 가로폭 계산 ─────────────────────────────────────────
    @staticmethod
    def calc_width_for_name(name: str) -> int:
        """종목명 픽셀 폭을 측정해 위젯 가로폭을 결정. 최소 MIN_W."""
        font = QFont("Malgun Gothic",8, QFont.Weight.Bold)
        fm = QFontMetrics(font)
        name_w = fm.horizontalAdvance(name)
        # 좌마진(14) + 정보~sparkline spacing(8) + sparkline(100) + 우마진(10) + 여유(6) = 138
        OVERHEAD = 138
        return max(StockWidget.MIN_W, name_w + OVERHEAD)

    # ── UI 구성 ────────────────────────────────────────────────────────────
    def _build_ui(self):
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # 클릭하면 포커스를 갖는다 — Esc 로 묶음을 풀려면 앱 창 하나는 활성이어야 한다.
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setFixedSize(self.W, self.COMPACT_H)

        # ── 카드 배경 프레임
        self.card = QFrame(self)
        self.card.setObjectName("card")
        self.card.setGeometry(0, 0, self.W, self.COMPACT_H)
        self._apply_card_style()

        # ── 상단 compact 영역 (좌: 정보 / 우: 당일 sparkline) ──────────
        self.compact = QWidget(self.card)
        self.compact.setGeometry(0, 0, self.W, self.COMPACT_H)
        self.compact.setStyleSheet("background: transparent;")

        # 계좌색 알약 — compact 다음에 만들어 그 위에 얹힌다. 색이 없으면 숨는다.
        self.account_bar = _AccountBar(self.card)
        self.account_bar.sync_geometry(self._compact_height)

        hl = QHBoxLayout(self.compact)
        hl.setContentsMargins(14, 5, 10, 5)
        hl.setSpacing(8)

        # 좌측: 종목명 + 가격 행
        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(1)

        # 1행: 종목명
        self.name_lbl = QLabel(display_name(self.data))
        self.name_lbl.setFont(QFont("Malgun Gothic",8, QFont.Weight.Bold))
        self.name_lbl.setStyleSheet(f"color: {C['subtext']};")
        info.addWidget(self.name_lbl)

        # 2행: 가격 + 등락률
        price_row = QHBoxLayout()
        price_row.setContentsMargins(0, 0, 0, 0)
        price_row.setSpacing(8)

        self.price_lbl = QLabel("─")
        self.price_lbl.setFont(QFont("Malgun Gothic",11, QFont.Weight.Bold))
        self.price_lbl.setStyleSheet(f"color: {C['text']};")
        price_row.addWidget(self.price_lbl)

        self.rate_lbl = QLabel("")
        self.rate_lbl.setFont(QFont("Malgun Gothic",9))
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
            f"color: {C['subtext']}; font-size: 11px; font-weight: bold;"
        )
        self.extended_price_lbl.setMinimumHeight(16)
        extended_row.addWidget(self.extended_price_lbl)

        self.extended_rate_lbl = QLabel("")
        self.extended_rate_lbl.setFont(self.rate_lbl.font())
        self.extended_rate_lbl.setStyleSheet(f"color: {C['subtext']}; font-size: 9px;")
        self.extended_rate_lbl.setMinimumHeight(16)
        extended_row.addWidget(self.extended_rate_lbl)

        self.extended_icon_lbl = QLabel("")
        self.extended_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.extended_icon_lbl.setFixedHeight(16)
        self.extended_icon_lbl.setStyleSheet("font-size: 8px; line-height: 16px;")
        extended_row.addWidget(self.extended_icon_lbl)
        extended_row.addStretch()

        self.extended_widgets = [self.extended_price_lbl, self.extended_rate_lbl, self.extended_icon_lbl]
        for widget in self.extended_widgets:
            widget.hide()
        info.addSpacing(2)
        info.addLayout(extended_row)
        hl.addLayout(info, 1)

        # 우측: 당일 sparkline 미니 차트
        self.sparkline = SparklineWidget(self.compact)
        hl.addWidget(self.sparkline, 0, Qt.AlignmentFlag.AlignVCenter)

        # ── 확장 패널 ────────────────────────────────────────────────────
        panel_h = self.EXPAND_H - self.COMPACT_H
        self.expand_panel = QWidget(self.card)
        self.expand_panel.setGeometry(0, self.COMPACT_H, self.W, panel_h)
        self.expand_panel.setStyleSheet("background: transparent;")
        self.expand_panel.hide()

        vl = QVBoxLayout(self.expand_panel)
        vl.setContentsMargins(14, 2, 14, 12)
        vl.setSpacing(2)

        # 구분선
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"background: {C['border']}; max-height: 1px; border: none;")
        vl.addWidget(sep)
        vl.addSpacing(2)

        # 상세 행 생성
        self.avg_row, self.avg_key, self.avg_val = self._make_row(vl, "평단가")
        self.fx_row, self.fx_key, self.fx_val = self._make_row(vl, "매수환율")
        self.qty_row, self.qty_key, self.qty_val = self._make_row(vl, "보유수량")
        self.invest_row, self.invest_key, self.invest_val = self._make_row(vl, "투자원금")
        self.eval_row, self.eval_key, self.eval_val = self._make_row(vl, "평가금액")

        # 손익 (강조)
        self.profit_row, self.profit_key, self.profit_val = self._make_row(vl, "평가손익", bold=True)
        self.fx_profit_row, self.fx_profit_key, self.fx_profit_val = self._make_row(vl, "환차손익")
        self.total_profit_row, self.total_profit_key, self.total_profit_val = self._make_row(vl, "총 평가손익", bold=True)
        self.prate_row, self.prate_key, self.prate_val = self._make_row(vl, "수익률", bold=True)

    # ── 외부에서 위젯 너비 변경 (통일 너비 적용용) ────────────────────
    def set_width(self, new_w: int):
        if new_w == self.W:
            return
        self.W = new_w
        cur_h = self._expanded_height() if self.is_expanded else self._compact_height
        self.setFixedWidth(new_w)
        self.card.setGeometry(0, 0, new_w, cur_h)
        self.compact.setGeometry(0, 0, new_w, self._compact_height)
        panel_h = self.EXPAND_H - self.COMPACT_H
        self.expand_panel.setGeometry(0, self._compact_height, new_w, panel_h)

    def _make_row(self, parent_layout, key_text: str, bold=False) -> tuple[QHBoxLayout, QLabel, QLabel]:
        """키-값 한 줄 생성, 값 QLabel 반환"""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)

        key_lbl = QLabel(key_text)
        key_lbl.setStyleSheet(f"color: {C['subtext']}; font-size: 10px;")
        # 미국 주식에서 노출되는 '달러 매입단가' (가장 긴 라벨) 가 잘리지 않을 폭.
        key_lbl.setFixedWidth(72)
        key_lbl.setFixedHeight(16)

        val_lbl = QLabel("─")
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
        return StockWidget._local_session_icon()

    # ── 데이터 갱신 ────────────────────────────────────────────────────────
    def _fetch_price(self):
        """현재가/등락률 갱신 (5초 주기). 폴러 위젯에서만 호출된다."""
        result = fetch_us_stock(self.data["code"]) if is_us_stock(self.data) else fetch_stock(self.data["code"])
        if result:
            self.apply_price_result(result)
            self.price_fetched.emit(self.data["code"], result)

    def apply_price_result(self, result: dict):
        """받아온 시세를 화면에 반영. 폴러 자신도, 중계받는 위젯도 같은 경로를 탄다."""
        self.data["name"] = result["name"]
        self.name_lbl.setText(display_name(self.data))
        self.current_price = result["price"]
        self._prev_close = float(result["price"] - result["change_price"])
        self._apply_price(result)
        self.price_updated.emit(self.uid)

    def _apply_card_style(self):
        """묶인 위젯은 테두리를 강조색으로 바꾼다. 테두리 두께는 그대로 1px 라
        선택/해제로 카드 안쪽 내용이 1px 씩 밀리지 않는다."""
        border = C["blue"] if self._selected else C["border"]
        background = C["surface"] if self._selected else C["bg"]
        self.card.setStyleSheet(f"""
            QFrame#card {{
                background: {background};
                border: 1px solid {border};
                border-radius: {self.RADIUS}px;
            }}
        """)

    def set_selected(self, selected: bool):
        selected = bool(selected)
        if selected == self._selected:
            return
        self._selected = selected
        self._apply_card_style()

    @property
    def is_selected(self) -> bool:
        return self._selected

    def set_account_color(self, color: str | None):
        """계좌색 막대 표시. 빈 값이면 감춘다 — 특정 계좌를 보는 중이면 전 위젯이
        같은 계좌라 구분할 이유가 없고, 계좌가 1개인 사용자에게도 보일 이유가 없다."""
        self.account_bar.set_color(color)

    def set_accounts(self, accounts: list[dict] | None):
        """계좌 목록 갱신 — 수정 창에서 계좌를 옮길 수 있게 한다.
        계좌가 1개뿐이면 StockDialog 가 알아서 선택 행을 넣지 않는다."""
        self._accounts = list(accounts or [])

    def set_usd_krw_rate(self, rate: float | None):
        self.usd_krw_rate = rate
        if self.current_price:
            self._update_detail(self.current_price)

    def set_us_return_basis(self, basis: str):
        self.us_return_basis = "usd" if basis == "usd" else "krw"
        if self.current_price:
            self._update_detail(self.current_price)

    def refresh_name(self):
        """미국 종목 이름 표시 방식(풀네임/티커)이 바뀐 뒤 이름 라벨을 다시 채운다."""
        self.name_lbl.setText(display_name(self.data))

    def _fetch_chart(self):
        """sparkline 갱신 (60초 주기). 폴러 위젯에서만 호출된다."""
        data = self._load_chart_data()
        self.apply_chart_data(data)
        self.chart_fetched.emit(self.data["code"], data)

    def _load_chart_data(self):
        """당일 분봉 우선, 비어있으면 최근 일봉 폴백. ("minute"|"daily", payload) 또는 None."""
        if is_us_stock(self.data):
            chart = fetch_us_minute_chart(self.data["code"])
        else:
            chart = fetch_minute_chart(self.data["code"])
        if chart and len(chart["prices"]) >= 2:
            return ("minute", chart)
        daily = fetch_us_daily_chart(self.data["code"]) if is_us_stock(self.data) else fetch_daily_chart(self.data["code"])
        return ("daily", daily) if daily else None

    def apply_chart_data(self, data):
        """sparkline 반영. 폴러 자신도, 중계받는 위젯도 같은 경로를 탄다.

        _prev_close 는 위젯마다 자기 시세 갱신에서 채워지므로 중계받은 쪽에서도
        분봉의 전일 종가 점선이 제 위치에 그려진다."""
        if not data:
            return
        kind, payload = data
        if kind == "minute":
            # 분봉 모드: 전일 종가 점선(=현재가 - 전일대비)도 함께 표시
            self.sparkline.set_data(payload["prices"], payload["open"], self._prev_close)
        else:
            # 일봉 모드: 최근 N일 캔들 차트로 폴백
            self.sparkline.set_candles(payload["candles"])

    def _apply_price(self, result: dict):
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
            color = C["red"]
            sign  = "▲"
        elif display_rate < 0:
            color = C["blue"]
            sign  = "▼"
        else:
            color = C["subtext"]
            sign  = "  "

        self.price_lbl.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: bold;")
        self.rate_lbl.setText(f"{sign}{abs(display_rate):.2f}%")
        self.rate_lbl.setStyleSheet(f"color: {color}; font-size: 9px;")
        self._apply_extended_price(result)

        self._update_detail(price)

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
        self.extended_price_lbl.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: bold;")
        self.extended_rate_lbl.setText(f"{sign}{abs(rate):.2f}%")
        self.extended_rate_lbl.setStyleSheet(f"color: {color}; font-size: 9px;")
        self.extended_icon_lbl.setText(session_icon)
        for widget in self.extended_widgets:
            widget.show()
        self._set_compact_height(self.EXTENDED_COMPACT_H)

    def _set_compact_height(self, height: int):
        old_height = self._compact_height
        if old_height == height:
            return
        self._compact_height = height
        if self.is_expanded:
            self.setFixedHeight(self._expanded_height())
            self.card.setGeometry(0, 0, self.W, self._expanded_height())
            self.compact.setGeometry(0, 0, self.W, height)
            self.expand_panel.setGeometry(0, height, self.W, self.expand_panel.height())
            self.account_bar.sync_geometry(height)
            self.layout_changed.emit(self.uid)
            return
        self.setFixedHeight(height)
        self.card.setGeometry(0, 0, self.W, height)
        self.compact.setGeometry(0, 0, self.W, height)
        self.account_bar.sync_geometry(height)
        self.layout_changed.emit(self.uid)

    def _expanded_height(self) -> int:
        return self.EXPAND_H + max(0, self._compact_height - self.COMPACT_H)

    def _update_detail(self, price: float):
        avg = self.data.get("avg_price", 0)
        qty = self.data.get("quantity", 0)
        metrics = stock_metrics(self.data, price, self.usd_krw_rate)
        invest = metrics["invest"]
        eval_ = metrics["eval"]
        profit = metrics["profit"]
        prate = metrics["profit_rate"]

        sign  = "+" if profit >= 0 else ""
        color = C["red"] if profit >= 0 else C["blue"]

        if is_us_stock(self.data):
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
        # 패널 높이를 종목 타입(EXPAND_H)에 맞춰 동기화 — 패널 바닥이 카드 바닥과 일치해야 마지막 행이 안 잘림
        self.expand_panel.setGeometry(0, self._compact_height, self.W, self.EXPAND_H - self.COMPACT_H)
        if self.is_expanded:
            expanded_h = self._expanded_height()
            self.setFixedHeight(expanded_h)
            self.card.setGeometry(0, 0, self.W, expanded_h)

    # ── 확장 / 축소 ────────────────────────────────────────────────────────
    def toggle_expand(self):
        if self.is_expanded:
            self.collapse()
        else:
            self.expand()

    SCREEN_MARGIN = 10   # 확장 위젯의 화면 가장자리 여백

    def expand(self):
        self.is_expanded = True
        self.expand_panel.show()
        expanded_h = self._expanded_height()
        self.setFixedHeight(expanded_h)
        self.card.setGeometry(0, 0, self.W, expanded_h)
        self.compact.setGeometry(0, 0, self.W, self._compact_height)
        self.expand_panel.setGeometry(0, self._compact_height, self.W, self.expand_panel.height())
        self.collapse_timer.start(5_000)   # 5초 뒤 자동 축소
        self._ensure_on_screen()           # 화면 밖이면 위로 이동

    def collapse(self):
        self.is_expanded = False
        self.expand_panel.hide()
        self.setFixedHeight(self._compact_height)
        self.card.setGeometry(0, 0, self.W, self._compact_height)
        self.compact.setGeometry(0, 0, self.W, self._compact_height)
        self.collapse_timer.stop()
        self._restore_pre_expand_pos()     # 임시 이동했으면 원위치

    def _ensure_on_screen(self):
        """확장 후 화면 하단을 넘어가면 위젯을 위로 이동.
        축소 시 _restore_pre_expand_pos() 에서 원위치 복귀."""
        x = self.x()
        y = self.y()
        h = self.height()   # 확장 후 실제 높이 (setFixedHeight 직후라 EXPAND_H 와 동일)

        # 위젯이 속한 모니터: frameGeometry().center() 는 막 확장된 직후라 늦게
        # 업데이트될 수 있어, 좌상단 점 기준으로 결정한다.
        screen = QApplication.screenAt(QPoint(x, y))
        if screen is None:
            screen = QApplication.primaryScreen()
        geo = screen.availableGeometry()

        bottom = y + h
        max_y  = geo.y() + geo.height() - self.SCREEN_MARGIN
        if bottom <= max_y:
            return  # 화면 안에 들어옴 — 이동 불필요
        new_y = max_y - h
        new_y = max(geo.y() + self.SCREEN_MARGIN, new_y)   # 위쪽도 화면 안에
        self._pre_expand_y = y
        self.move(x, new_y)
        self.raise_()    # 다른 위젯과 겹쳐도 위에 표시

    def _restore_pre_expand_pos(self):
        if getattr(self, "_pre_expand_y", None) is not None:
            self.move(self.x(), self._pre_expand_y)
            self._pre_expand_y = None

    # ── 드래그 이동 + 클릭 토글 ──────────────────────────────────────────
    DRAG_THRESHOLD = 4   # 이 거리 이상 움직이면 드래그로 간주

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos  = event.globalPosition().toPoint() - self.pos()
            self._press_pos = event.globalPosition().toPoint()
            self._moved     = False

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and self._drag_pos:
            if not self._moved and self._press_pos:
                delta = event.globalPosition().toPoint() - self._press_pos
                if abs(delta.x()) > self.DRAG_THRESHOLD or abs(delta.y()) > self.DRAG_THRESHOLD:
                    self._moved = True
            if self._moved:
                before = self.pos()
                self.move(event.globalPosition().toPoint() - self._drag_pos)
                if self._selected:
                    # 묶인 위젯들은 이 위젯이 움직인 만큼 따라 움직인다. 절대 좌표가
                    # 아니라 이동량을 보내야 서로의 간격이 그대로 유지된다.
                    self.dragged.emit(self.uid, self.pos() - before)

    def mouseReleaseEvent(self, event):
        # 드래그가 아니었으면(거의 안 움직임) = 클릭 → 확장/축소 토글
        if event.button() == Qt.MouseButton.LeftButton and not self._moved:
            self.toggle_expand()
        elif event.button() == Qt.MouseButton.LeftButton and self._selected:
            self.drag_finished.emit(self.uid)
        self._drag_pos  = None
        self._press_pos = None
        self._moved     = False

    # ── 우클릭 메뉴 ────────────────────────────────────────────────────────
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
            self._open_edit()
        elif action == memo_act:
            self.memo_requested.emit(self.data["code"])
        elif action == del_act:
            self.deleted.emit(self.uid)
            self.close()

    def _open_edit(self):
        self.prev_account_id = self.data.get("account_id", "")
        dlg = StockDialog(data=self.data, accounts=self._accounts)
        if dlg.exec():
            new = dlg.get_data()
            self.data["avg_price"] = new["avg_price"]
            self.data["quantity"]  = new["quantity"]
            # 계좌를 바꿨으면 그대로 계좌 간 이동이다 — uid 가 유지되므로 위젯
            # 위치·메모는 그대로 따라간다.
            if new.get("account_id"):
                self.data["account_id"] = new["account_id"]
            if "buy_exchange_rate" in new:
                self.data["buy_exchange_rate"] = new["buy_exchange_rate"]
            else:
                self.data.pop("buy_exchange_rate", None)
            if self.current_price:
                self._update_detail(self.current_price)
            self.edited.emit(self.uid)


# ─── 폭이 모자라면 …로 줄이고, 줄였을 때만 hover 툴팁으로 전체 표시하는 라벨 ──
class ElidedLabel(QLabel):
    """할당된 폭을 넘는 텍스트는 끝을 …로 줄여 표시하고, 줄여진 경우에만 마우스를
    올렸을 때(hover) 전체 텍스트를 툴팁으로 보여준다. 위젯 폭을 고정해도 긴 이름이
    레이아웃을 밀지 않도록 minimumSizeHint 를 0 으로 둬 폭이 줄어들 수 있게 한다."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = ""
        self.setMinimumWidth(0)
        self.setTextFull(text)

    def setTextFull(self, text: str):
        self._full = text or ""
        self._apply_elide()

    def fullText(self) -> str:
        return self._full

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        # 원하는 폭은 '전체 텍스트' 기준 (현재 줄여진 텍스트가 아니라) — 레이아웃이
        # 공간이 있으면 전부 보여주고, 모자라면 stretch/max 로 줄여 …로 만든다.
        h = super().sizeHint().height()
        return QSize(self.fontMetrics().horizontalAdvance(self._full) + 2, h)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self):
        fm = self.fontMetrics()
        elided = fm.elidedText(self._full, Qt.TextElideMode.ElideRight, max(0, self.width()))
        super().setText(elided)
        self.setToolTip(self._full if elided != self._full else "")


# ─── 관심종목 압축 행 (태그 그룹 안에 들어감) ─────────────────────────────────
class CompactWatchRow(QWidget):
    """태그 그룹 위젯이 펼쳐질 때 아래로 나오는 초압축 관심종목 한 행.

    한 줄에 종목명 + 현재가 + 등락률 + 미니 일봉 스파크라인만 담는다. 보유
    StockWidget 보다 훨씬 작다. 자체적으로 일봉 기준 시세를 60초마다 폴링한다.
    """

    ROW_H   = 38
    SPARK_W = 80
    SPARK_H = 30
    POLL_MS = 60_000
    STAGGER_MS = 500
    POPUP_SCALE = 7.5            # hover 시 확대 팝업 배율 (기존 2.5의 3배)
    POPUP_BASE_MONTHS = 3        # 기준 기간(이 기간에서 팝업 가로폭 = SPARK_W*POPUP_SCALE)
    TRADING_DAYS_PER_MONTH = 21  # 1개월 ≈ 21 거래일 (표시 캔들 수 환산)
    MINI_CANDLES = 30            # 행에 박힌 미니 차트에 표시할 일봉 수
    POPUP_WEEK_BARS  = 40        # 확대 팝업 주봉 표시 개수(고정)
    POPUP_MONTH_BARS = 24        # 확대 팝업 월봉 표시 개수(고정)

    def __init__(self, item: dict, stagger_idx: int = 0, parent=None, ma_settings: dict | None = None,
                 pin_controller=None):
        super().__init__(parent)
        self.data = item
        self.current_price: float = 0.0
        self._chart_popup: ChartPopup | None = None
        self._pin = pin_controller   # 확대 팝업 고정/hover 조율자 (공유, 매니저가 주입)
        self._raw_daily: list[dict] = []      # 집계 전 일봉 — 팝업에서 봉주기를 바꿀 때 다시 집계
        self._popup_unit: str | None = None   # 고정 팝업에서 D/W/M 로 임시 변경한 주기 (None=기본)
        # 확대 팝업 표시 설정(이동평균선·종목명·표시 기간) — 매니저가 넘긴 공유 dict 참조(제자리 갱신).
        self._ma_settings = ma_settings if ma_settings is not None else {
            "ma5": True, "ma20": True, "ma60": True, "show_name": True, "popup_months": 3,
            "axis_date": False, "axis_price": False,
        }
        self.setFixedHeight(self.ROW_H)
        self._build_ui()
        # 일봉 차트 위 hover → 확대 팝업 (이벤트 필터로 Enter/Leave 감지)
        self.sparkline.installEventFilter(self)
        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._fetch)
        QTimer.singleShot(stagger_idx * self.STAGGER_MS, self._start)

    def _start(self):
        self.poll_timer.start(self.POLL_MS)
        self._fetch()

    def stop(self):
        self.poll_timer.stop()
        if self._pin is not None:
            self._pin.forget(self)
        self.hide_chart_popup()

    # ── 일봉 차트 hover/클릭 → 컨트롤러가 고정/hover 조율 (팝업 1개만) ──────────
    def eventFilter(self, obj, event):
        if obj is self.sparkline and self._pin is not None:
            if event.type() == QEvent.Type.Enter:
                self._pin.on_enter(self)
            elif event.type() == QEvent.Type.Leave:
                self._pin.on_leave(self)
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        # 행 아무 곳이나 클릭 → 확대 팝업 고정/해제/전환 (자식 위젯 클릭도 전파됨)
        if self._pin is not None:
            self._pin.on_click(self)
            event.accept()
        else:
            super().mousePressEvent(event)

    def _active_ma_periods(self) -> tuple:
        """관리창 체크 상태에 따라 표시할 이동평균 기간들 (예: (5, 20, 60))."""
        s = self._ma_settings or {}
        return tuple(p for p, key in ((5, "ma5"), (20, "ma20"), (60, "ma60")) if s.get(key, True))

    def _popup_months(self) -> int:
        """일봉 확대 차트 조회 기간(3개월~5년). 관리창 값(공유 dict)을 따른다."""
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
            chart_w = round(self.SPARK_W * self.POPUP_SCALE)                # 3개월 고정폭
            scroll_limit = max(0, months * self.TRADING_DAYS_PER_MONTH - display_count)
        else:
            # 주/월봉: 고정 개수 뷰포트 + 받아 둔 이력(5년) 전체를 스크롤.
            display_count = self.POPUP_WEEK_BARS if unit == "week" else self.POPUP_MONTH_BARS
            chart_w = round(self.SPARK_W * self.POPUP_SCALE)
            scroll_limit = max(0, len(candles) - display_count)
        chart_h = round(self.SPARK_H * self.POPUP_SCALE)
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
        # '종목명표시'가 켜져 있으면 차트 배경에 깔 종목명을 넘긴다(꺼져 있으면 빈 값).
        s = self._ma_settings or {}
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
        hl = QHBoxLayout(self)
        hl.setContentsMargins(10, 1, 8, 1)
        hl.setSpacing(6)

        # 이름은 왼쪽에 두고, 남는 폭(아래 addStretch)을 이름과 가격 사이로 보내
        # 가격·등락률·일봉 차트를 오른쪽에 뭉쳐 붙인다. 폭이 모자라면(긴 이름)
        # 이름이 …로 줄고 hover 시 전체 표시.
        self.name_lbl = ElidedLabel(display_name(self.data))
        self.name_lbl.setFont(QFont("Malgun Gothic", 9))
        self.name_lbl.setStyleSheet(f"color: {C['subtext']};")
        hl.addWidget(self.name_lbl)

        # 남는 폭은 여기로 — 가격/등락률/차트가 오른쪽에 붙는다
        hl.addStretch()

        self.price_lbl = QLabel("─")
        self.price_lbl.setFont(QFont("Malgun Gothic", 10, QFont.Weight.Bold))
        self.price_lbl.setStyleSheet(f"color: {C['text']};")
        hl.addWidget(self.price_lbl)

        self.rate_lbl = QLabel("")
        self.rate_lbl.setFont(QFont("Malgun Gothic", 9))
        self.rate_lbl.setStyleSheet(f"color: {C['subtext']};")
        hl.addWidget(self.rate_lbl)

        self.sparkline = SparklineWidget(self, width=self.SPARK_W, height=self.SPARK_H)
        hl.addWidget(self.sparkline, 0, Qt.AlignmentFlag.AlignVCenter)

    def _fetch(self):
        # 지수/국내/해외를 타입·시장에 맞게 라우팅 (fetch_watch_* 가 분기)
        result = fetch_watch_quote(self.data)
        if result:
            self._apply_price(result)
        # 5년치 일봉 이력(캐시: 전체는 30분마다, 평소엔 최근분만 받아 이어 붙임)을 원본으로
        # 보관한다. 확대 팝업의 스크롤·이동평균·주/월봉 전환이 모두 이걸 다시 집계해 쓴다.
        # 미니 차트에는 기본 주기로 집계한 최근 일부(MINI_CANDLES)만 표시한다.
        candles = get_watch_daily(self.data)
        if candles:
            self._raw_daily = candles
            self.sparkline.set_candles(aggregate_candles(candles, self._candle_unit()),
                                       display_count=self.MINI_CANDLES)

    def refresh_name(self):
        self.name_lbl.setTextFull(display_name(self.data))

    def _apply_price(self, result: dict):
        self.data["name"] = result["name"]
        self.name_lbl.setTextFull(display_name(self.data))
        self.current_price = result["price"]
        price = result["price"]
        rate  = result["change_rate"]
        self.price_lbl.setText(format_watch_price(self.data, price))
        if rate > 0:
            color, sign = C["red"], "▲"
        elif rate < 0:
            color, sign = C["blue"], "▼"
        else:
            color, sign = C["subtext"], "  "
        self.price_lbl.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: bold;")
        self.rate_lbl.setText(f"{sign}{abs(rate):.2f}%")
        self.rate_lbl.setStyleSheet(f"color: {color}; font-size: 10px;")


# ─── 태그 그룹 헤더 (드래그 이동 + 클릭 펼침/접힘 + 고정 버튼) ────────────────
class _GroupHeader(QWidget):
    """태그 그룹 위젯의 헤더. 색 점 + 태그명 + 개수 + 펼침 표시(▸/▾) + 고정(📌).

    헤더를 드래그하면 그룹 창이 이동하고, 클릭(이동 없음)하면 펼침/접힘 토글.
    고정 버튼은 자식 QPushButton 이라 클릭이 헤더로 전파되지 않는다(펼침 토글과
    분리). 고정 버튼은 펼쳐진 상태에서만 보인다.
    """

    DRAG_THRESHOLD = 4

    def __init__(self, group, title: str, color: str, parent=None):
        super().__init__(parent)
        self._group = group
        self._drag_off = None
        self._press = None
        self._moved = False
        self.setFixedHeight(group.HEADER_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        hl = QHBoxLayout(self)
        hl.setContentsMargins(12, 0, 6, 0)
        hl.setSpacing(7)

        self.dot = QLabel()
        self.dot.setFixedSize(9, 9)
        self.dot.setStyleSheet(f"background: {color}; border-radius: 4px;")
        hl.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)

        # 태그명도 길면 …로 줄이고 hover 시 전체 표시 (고정 폭에서 넘침 방지)
        self.title_lbl = ElidedLabel(title)
        self.title_lbl.setFont(QFont("Malgun Gothic", 10, QFont.Weight.Bold))
        self.title_lbl.setStyleSheet(f"color: {C['text']};")
        self.title_lbl.setMaximumWidth(max(40, group.W - 115))
        hl.addWidget(self.title_lbl)

        self.count_lbl = QLabel("")
        self.count_lbl.setFont(QFont("Malgun Gothic", 9))
        self.count_lbl.setStyleSheet(f"color: {C['subtext']};")
        hl.addWidget(self.count_lbl)
        hl.addStretch()

        self.chev = QLabel("▸")
        self.chev.setStyleSheet(f"color: {C['subtext']}; font-size: 10px;")
        hl.addWidget(self.chev, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pin_btn = QPushButton("📌")
        self.pin_btn.setFixedSize(22, 22)
        self.pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_btn.setToolTip("고정 — 마우스가 벗어나도 계속 펼침")
        self.pin_btn.clicked.connect(group.toggle_pin)
        hl.addWidget(self.pin_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.pin_btn.hide()
        self.set_pinned(False)

    def set_count(self, n: int):
        self.count_lbl.setText(f"({n})")

    def set_appearance(self, title: str, color: str):
        """태그 이름/색만 제자리 갱신 (멤버 재조회 없이)."""
        self.title_lbl.setTextFull(title)
        self.dot.setStyleSheet(f"background: {color}; border-radius: 4px;")

    def set_expanded(self, expanded: bool):
        self.chev.setText("▾" if expanded else "▸")
        self.pin_btn.setVisible(expanded)

    def set_pinned(self, pinned: bool):
        if pinned:
            self.pin_btn.setStyleSheet(
                f"QPushButton {{ background: {C['blue']}; border: none; border-radius: 6px; }}"
            )
        else:
            self.pin_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; border-radius: 6px; }}"
                f"QPushButton:hover {{ background: {C['surface']}; }}"
            )

    # ── 드래그 이동 + 클릭 토글 ──────────────────────────────────────────
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_off = event.globalPosition().toPoint() - self._group.pos()
            self._press = event.globalPosition().toPoint()
            self._moved = False

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and self._drag_off is not None:
            if not self._moved and self._press is not None:
                delta = event.globalPosition().toPoint() - self._press
                if abs(delta.x()) > self.DRAG_THRESHOLD or abs(delta.y()) > self.DRAG_THRESHOLD:
                    self._moved = True
            if self._moved:
                self._group.move(event.globalPosition().toPoint() - self._drag_off)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not self._moved:
            self._group.toggle_expand()
        self._drag_off = None
        self._press = None
        self._moved = False


# ─── 태그 그룹 위젯 (관심종목을 태그별로 묶는 떠있는 위젯) ─────────────────────
class TagGroupWidget(QWidget):
    """태그(또는 '태그 없음') 하나에 대응하는 떠있는 그룹 위젯.

    접힘 상태에서는 헤더(색 점 + 태그명 + 개수)만 보이고, 헤더를 클릭하면 해당
    태그의 관심종목들이 아래로 펼쳐진다. 고정(📌)하면 마우스가 벗어나도 계속
    펼쳐져 있고, 고정하지 않으면 마우스가 위젯을 벗어날 때 자동으로 접힌다.
    """

    pin_toggled      = pyqtSignal(str, bool)   # group_key, pinned
    manage_requested = pyqtSignal()

    # 고정 폭 — 가장 긴 이름에 맞춰 늘리지 않고 모두 같은 폭. 짧은 이름(지수·국내
    # 종목)은 그대로 보이고, 폭을 넘는 긴 이름만 …로 줄여 hover 시 전체 표시.
    # 값: 지수명(다우존스 등) + 긴 지수값(50,571.96) + 등락률 + 미니차트가 간격
    # 없이 들어가는 선.
    WIDTH    = 324
    HEADER_H = 38
    RADIUS   = 13
    PANEL_TOP = 4
    PANEL_BOTTOM = 8
    COLLAPSE_POLL_MS = 250
    SCREEN_MARGIN = 10

    def __init__(self, group_key: str, title: str, color: str, items: list[dict],
                 width: int | None = None, pinned: bool = False, stagger_base: int = 0,
                 ma_settings: dict | None = None, pin_controller=None):
        super().__init__()
        self.group_key = group_key
        self.title = title
        self.color = color
        self.items = items
        self.ma_settings = ma_settings   # 확대 팝업 이동평균선 표시 설정 (공유 dict)
        self._pin_controller = pin_controller   # 확대 팝업 고정/hover 조율자 (공유)
        self.pinned = bool(pinned)
        self.is_expanded = self.pinned
        self.W = width or self.WIDTH
        self.rows: list[CompactWatchRow] = []
        self._pre_expand_y = None

        # 고정 안 한 상태에서 마우스가 벗어나면 접도록 주기적으로 커서 위치를 확인.
        # (자식 위젯 위로 이동할 때의 leaveEvent 오작동을 피하려 폴링 방식 사용)
        self._hover_timer = QTimer(self)
        self._hover_timer.timeout.connect(self._check_hover)

        self._build_ui(title, stagger_base)
        self._relayout()
        if self.pinned:
            self.header.set_pinned(True)

    def showEvent(self, event):
        super().showEvent(event)
        # 종목 위젯과 같은 이유 — Win11 이 카드 바깥에 그리는 회색 테두리 차단
        disable_win11_dwm_chrome(int(self.winId()))

    def _panel_h(self) -> int:
        return self.PANEL_TOP + len(self.rows) * CompactWatchRow.ROW_H + self.PANEL_BOTTOM

    # ── UI 구성 ────────────────────────────────────────────────────────────
    def _build_ui(self, title: str, stagger_base: int):
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self.card = QFrame(self)
        self.card.setObjectName("card")
        self.card.setStyleSheet(f"""
            QFrame#card {{
                background: {C['bg']};
                border: 1px solid {C['border']};
                border-radius: {self.RADIUS}px;
            }}
        """)

        # 헤더
        self.header = _GroupHeader(self, title, self.color, parent=self.card)
        self.header.set_count(len(self.items))

        # 펼침 패널
        self.panel = QWidget(self.card)
        self.panel.setStyleSheet("background: transparent;")
        pv = QVBoxLayout(self.panel)
        pv.setContentsMargins(0, 0, 0, self.PANEL_BOTTOM - 2)
        pv.setSpacing(0)
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"background: {C['border']}; max-height: 1px; border: none;")
        pv.addWidget(sep)
        pv.addSpacing(self.PANEL_TOP - 1)
        for i, item in enumerate(self.items):
            row = CompactWatchRow(item, stagger_idx=stagger_base + i, parent=self.panel,
                                  ma_settings=self.ma_settings, pin_controller=self._pin_controller)
            self.rows.append(row)
            pv.addWidget(row)
        self.panel.hide()

    # ── 레이아웃(현재 펼침 상태에 맞춰 크기·자식 배치) ────────────────────
    def _relayout(self):
        total_h = self.HEADER_H + (self._panel_h() if self.is_expanded else 0)
        self.setFixedSize(self.W, total_h)
        self.card.setGeometry(0, 0, self.W, total_h)
        self.header.setGeometry(0, 0, self.W, self.HEADER_H)
        self.panel.setGeometry(0, self.HEADER_H, self.W, self._panel_h())
        self.panel.setVisible(self.is_expanded)
        self.header.set_expanded(self.is_expanded)

    def set_width(self, new_w: int):
        if new_w == self.W:
            return
        self.W = new_w
        self._relayout()

    def refresh_names(self):
        for row in self.rows:
            row.refresh_name()

    def set_appearance(self, title: str, color: str):
        """멤버는 그대로 둔 채 태그 이름/색만 갱신 — 재생성·재조회 없음."""
        self.title = title
        self.color = color
        self.header.set_appearance(title, color)

    # ── 펼침 / 접힘 / 고정 ────────────────────────────────────────────────
    def toggle_expand(self):
        if self.is_expanded:
            self.collapse()
            if self.pinned:
                # 펼친 그룹을 직접 접으면 고정도 해제
                self.pinned = False
                self.header.set_pinned(False)
                self.pin_toggled.emit(self.group_key, False)
        else:
            self.expand()

    def expand(self):
        if self.is_expanded:
            return
        self.is_expanded = True
        self._relayout()
        self._ensure_on_screen()
        self.raise_()
        if not self.pinned:
            self._hover_timer.start(self.COLLAPSE_POLL_MS)

    def collapse(self):
        if not self.is_expanded:
            return
        self.is_expanded = False
        self._hover_timer.stop()
        self._relayout()
        self._restore_pre_expand_pos()

    def toggle_pin(self):
        self.pinned = not self.pinned
        self.header.set_pinned(self.pinned)
        if self.pinned:
            if not self.is_expanded:
                self.expand()
            self._hover_timer.stop()
        else:
            if self.is_expanded:
                self._hover_timer.start(self.COLLAPSE_POLL_MS)
        self.pin_toggled.emit(self.group_key, self.pinned)

    def _check_hover(self):
        if self.pinned or not self.is_expanded:
            self._hover_timer.stop()
            return
        if not self.frameGeometry().contains(QCursor.pos()):
            self.collapse()

    # ── 펼침 시 화면 밖이면 위로 이동, 접힐 때 원위치 ─────────────────────
    def _ensure_on_screen(self):
        x, y, h = self.x(), self.y(), self.height()
        screen = QApplication.screenAt(QPoint(x, y)) or QApplication.primaryScreen()
        geo = screen.availableGeometry()
        max_y = geo.y() + geo.height() - self.SCREEN_MARGIN
        if y + h <= max_y:
            return
        new_y = max(geo.y() + self.SCREEN_MARGIN, max_y - h)
        self._pre_expand_y = y
        self.move(x, new_y)

    def _restore_pre_expand_pos(self):
        if self._pre_expand_y is not None:
            self.move(self.x(), self._pre_expand_y)
            self._pre_expand_y = None

    # ── 우클릭: 관심종목 관리 ─────────────────────────────────────────────
    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(TRAY_MENU_STYLE)
        manage_act = menu.addAction("⭐   관심종목 관리")
        if menu.exec(event.globalPos()) == manage_act:
            # 관리 → 그룹 재구성(이 위젯 파괴 가능)이 contextMenu 처리 중에 일어나
            # 크래시하지 않도록, 이벤트 루프로 넘겨 안전하게 연다.
            QTimer.singleShot(0, self.manage_requested.emit)
