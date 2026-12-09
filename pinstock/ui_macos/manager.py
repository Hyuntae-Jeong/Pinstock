"""macOS 환경의 메인 오케스트레이션.

- stocks.json 로드/저장
- 종목별 시세/차트 백그라운드 폴링
- 메뉴바 아이콘 → 팝오버 토글
- 종목 추가/관리/Excel 다이얼로그는 ui_windows 모듈 재사용
"""

import os
import copy
import shutil
import threading
from datetime import datetime, date

from PyQt6.QtCore import Qt, QObject, QTimer, QEvent, QPoint, pyqtSignal
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu

from ..__version__ import __version__
from ..core import updater, stock_index
from ..core.api import (
    fetch_stock, fetch_minute_chart, fetch_daily_chart,
    fetch_us_stock, fetch_us_minute_chart, fetch_us_daily_chart,
    fetch_usd_krw_rate, fetch_watch_quote,
)
from ..core.watch_daily import get_watch_daily
from ..ui_windows.chart_widget import PinController
from ..core.autostart import autostart_supported, is_autostart_enabled, set_autostart
from ..core.restart import launch_relaunch
from ..core.portfolio import (
    is_us_stock, portfolio_totals, get_us_name_mode, set_us_name_mode,
)
from ..core.reveal import reveal_in_file_manager
from ..core.storage import (
    CONFIG_FILE, BACKUP_FILE,
    ConfigLoadError, read_config, write_config_atomic, rotate_daily_backup,
    export_stocks_to_excel, import_stocks_from_excel, normalize_stocks_schema,
    normalize_watchlist_schema, normalize_tags, prune_watch_tags, normalize_memo,
    normalize_stock_memos, normalize_detached,
    ACCOUNT_FILTER_ALL, ensure_accounts, normalize_account_filter, stock_in_account,
    merge_account_duplicates, reconcile_imported_accounts,
)
from ..ui_windows.manage_dialog import (
    BuyPreviewDialog, StockDialog, ManageStocksDialog, ManageWatchlistDialog,
    ImportModeDialog, AccountManagerDialog, fetch_quote_for_stock,
)
from ..ui_common.update_dialog import UpdateDialog
from ..ui_common.help_dialog import HelpDialog
from ..ui_common.confirm import confirm, confirm_delete, notify
from ..ui_common.memo_dialog import MemoDialog
from ..ui_common.stock_memo_list_dialog import StockMemoListDialog

from .popover import Popover
from .menubar import MenuBarIcon


# ─── 자동 업데이트 체크 설정 (Windows 매니저와 동일) ──────────────────────
# 하루 1회 — 오늘 이미 확인했으면(last_check_date == 오늘) 껐다 켜도 다시 확인하지 않는다.
_AUTO_CHECK_STARTUP_DELAY_MS = 5 * 1000        # 앱 시작 후 5초 뒤 (차트 다 뜬 뒤)
_PREV_ERROR_CHECK_DELAY_MS = 1500              # 시작 직후 1.5초


# ─── 메뉴 체크 표시 ───────────────────────────────────────────────────────────
# 네이티브 체크는 별도 인디케이터 칸에 시스템 스타일로 그려져 라벨과 따로 논다.
# 대신 라벨 앞에 단색 ✓ 를 넣으면 메뉴 폰트·색(다크모드 포함)을 그대로 물려받아
# 글자와 자연스럽게 붙는다. 켜짐이면 ✓, 꺼짐이면 마커 없이 텍스트만.
_CHECK_PREFIX = "✓   "
_LABEL_ASSETS_HIDDEN = "자산 정보 숨기기"
_LABEL_AUTOSTART = "시작 시 자동 실행"


def _checkmark_text(label: str, checked: bool) -> str:
    return (_CHECK_PREFIX if checked else "") + label


class _UpdateCheckSignals(QObject):
    """백그라운드 fetch 결과를 메인 스레드로 안전하게 옮기는 통로."""
    done = pyqtSignal(object)   # ReleaseInfo or None


# ─── 종목별 시세/차트 폴링 워커 ───────────────────────────────────────────────
class StockFetcher(QObject):
    """한 종목의 가격(5초)/차트(60초) 폴링.
    Windows StockWidget 안에 있던 _fetch_price/_fetch_chart 로직과 같다."""

    price_updated  = pyqtSignal(str, dict)            # code, result
    minute_updated = pyqtSignal(str, list, float)     # code, prices, open_price
    daily_updated  = pyqtSignal(str, list)            # code, candles

    STAGGER_MS = 600

    def __init__(self, stock: dict, stagger_idx: int = 0, parent: QObject | None = None):
        super().__init__(parent)
        self.stock = stock
        self.code = stock["code"]
        self._prev_change_price: int = 0

        self.price_timer = QTimer(self)
        self.price_timer.timeout.connect(self._fetch_price)

        self.chart_timer = QTimer(self)
        self.chart_timer.timeout.connect(self._fetch_chart)

        QTimer.singleShot(stagger_idx * self.STAGGER_MS, self._start)

    def _start(self):
        self.price_timer.start(5_000)
        self.chart_timer.start(60_000)
        self._fetch_price()
        self._fetch_chart()

    def _fetch_price(self):
        result = fetch_us_stock(self.code) if is_us_stock(self.stock) else fetch_stock(self.code)
        if result:
            self._prev_change_price = int(result.get("change_price", 0))
            self.price_updated.emit(self.code, result)

    def _fetch_chart(self):
        if is_us_stock(self.stock):
            chart = fetch_us_minute_chart(self.code)
        else:
            chart = fetch_minute_chart(self.code)
        if chart and len(chart["prices"]) >= 2:
            self.minute_updated.emit(self.code, chart["prices"], chart["open"])
        else:
            daily = fetch_us_daily_chart(self.code) if is_us_stock(self.stock) else fetch_daily_chart(self.code)
            if daily:
                self.daily_updated.emit(self.code, daily["candles"])

    def stop(self):
        self.price_timer.stop()
        self.chart_timer.stop()


# ─── 관심종목 일봉 폴링 워커 ───────────────────────────────────────────────────
class WatchFetcher(QObject):
    """한 관심종목의 일봉 기준 시세 폴링 (60초). 보유 워커(StockFetcher)와 달리
    분봉을 쓰지 않고 현재가(전일대비) + 일봉 캔들만 가져온다."""

    price_updated = pyqtSignal(str, dict)    # code, result (현재가 + 전일대비)
    daily_updated = pyqtSignal(str, list)    # code, candles

    STAGGER_MS = 600
    INTERVAL_MS = 60_000

    def __init__(self, item: dict, stagger_idx: int = 0, parent: QObject | None = None,
                 ma_settings: dict | None = None):
        super().__init__(parent)
        self.item = item
        self.code = item["code"]
        self._ma_settings = ma_settings if ma_settings is not None else {}
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._fetch)
        QTimer.singleShot(stagger_idx * self.STAGGER_MS, self._start)

    def _start(self):
        self.timer.start(self.INTERVAL_MS)
        self._fetch()

    def _fetch(self):
        # 지수/국내/해외를 타입·시장에 맞게 라우팅 (fetch_watch_* 가 분기)
        result = fetch_watch_quote(self.item)
        if result:
            self.price_updated.emit(self.code, result)
        # 5년치 일봉 이력(캐시: 전체는 30분마다, 평소엔 최근분만 받아 이어 붙임)을 집계 전
        # 그대로 넘긴다. 봉주기 집계는 행 WatchRow.apply_daily / 확대 팝업이 한다.
        candles = get_watch_daily(self.item)
        if candles:
            self.daily_updated.emit(self.code, candles)

    def stop(self):
        self.timer.stop()


# ─── 매니저 ─────────────────────────────────────────────────────────────────
class MacAppManager(QObject):
    """macOS Pinstock 메인 매니저."""

    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app
        # popover 가 현재 떠 있는지 명시적으로 추적하는 단일 진실값.
        # 토글/표시에서 직접 갱신하며, isVisible() 에 의존하지 않는다.
        # 이유: macOS 에서 Qt.Tool(NSPanel) 은 앱이 inactive 가 되면
        # hidesOnDeactivate 로 Cocoa 레벨에서 숨겨지지만 Qt 의 isVisible() 은
        # True 로 남는 desync 가 있다 — 그 상태로 토글하면 "이미 열림 → hide"
        # 로만 읽혀 외부 클릭 후 아이콘이 먹통 된다. 그래서 외부 클릭(=앱
        # 비활성)으로 popover 가 사라지면 이 플래그를 False 로 맞춰, 다음 트레이
        # 클릭이 정상적으로 "열기" 로 동작하게 한다.
        self._popover_shown: bool = False
        app.installEventFilter(self)
        app.applicationStateChanged.connect(self._on_app_state_changed)

        self.stocks: list[dict] = []
        # 계좌 레지스트리 {id,name,color} — 보유 종목만 소속을 가진다. 관심종목은
        # 계좌 개념 없이 전 계좌가 하나의 목록을 공유한다.
        self.accounts: list[dict] = []
        self.watchlist: list[dict] = []   # 관심종목 — 보유와 독립된 별도 목록
        self.watch_tags: list[dict] = []  # 관심종목 태그 레지스트리 {id,name,color}
        # 확대 일봉 팝업 이동평균선 표시 설정 — 관심 행/hover 팝업이 공유(제자리 갱신).
        self.watch_ma: dict = {"ma5": True, "ma20": True, "ma60": True,
                               "show_name": True, "popup_months": 3,
                               "axis_date": False, "axis_price": False,
                               "show_volume": False, "candle_unit": "day"}
        # 확대 팝업 고정/hover 조율자 — 모든 관심 행이 공유 (팝업 한 번에 1개만)
        self.watch_pin_controller = PinController()
        self.fetchers: dict[str, StockFetcher] = {}
        self.watch_fetchers: dict[str, WatchFetcher] = {}   # 관심종목 일봉 폴러
        self.current_prices: dict[str, float] = {}
        self.usd_krw_rate: float | None = None
        # 마지막 폴링 결과 캐시. set_stocks() 가 행 위젯을 폐기·재생성하면
        # 차트가 다음 60초 폴링 전까지 비어보여서, 직후에 다시 주입해 채운다.
        self.last_price_result: dict[str, dict] = {}
        self.last_minute_data:  dict[str, tuple[list, float]] = {}
        self.last_daily_data:   dict[str, list] = {}
        # 관심종목 캐시 — 분리/도킹으로 관심 뷰가 창을 옮길 때 즉시 재주입해 '─' 깜빡임 제거.
        self.last_watch_price:  dict[str, dict] = {}
        self.last_watch_daily:  dict[str, list] = {}

        # 설정 로드 (Windows 와 동일 스키마)
        self.master_visible: bool = True
        self.master_pos: list | None = None
        self.assets_hidden: bool = False
        self.us_return_basis: str = "krw"   # 미국 주식 수익률 표시 기준 (krw|usd)
        self.popover_opacity: float = 1.0
        self.popover_height: int | None = None
        self.popover_offset: list[int] | None = None
        self.pinned: bool = False
        self.market_filter: str = "ALL"
        # 계좌 필터 — 'ALL'(전 계좌) 또는 계좌 id 하나. 시장 필터와 AND 로 결합한다.
        self.account_filter: str = ACCOUNT_FILTER_ALL
        # 분리(detach) 상태 — 보유/관심 중 하나를 독립 창으로 분리(한쪽만 분리 정책).
        # detached_view 가 None 이면 둘 다 메인 팝오버에 탭으로 있다.
        self.detached_view: str | None = None
        self.detached_window: Popover | None = None
        self.detached_pos: list[int] | None = None
        self.detached_height: int | None = None
        self.detached_pinned: bool = False
        self.detached_opacity: float = 1.0
        self.detached_market_filter: str = "ALL"
        self.detached_account_filter: str = ACCOUNT_FILTER_ALL
        # 투자 메모장 — 앱 전체 단일 메모 {text, updated_at}. 모드리스 창은 1개만 띄운다.
        self.memo: dict = {"text": "", "updated_at": None}
        self._memo_dialog: MemoDialog | None = None
        # 종목별 메모 — 종목 코드별 모드리스 창. 여러 종목 메모를 동시에 띄울 수 있다.
        self._stock_memo_dialogs: dict[str, MemoDialog] = {}
        # 종목별 메모 저장소 — {code: {text, updated_at, geometry, name}}. 종목 dict 와
        # 분리돼 있어 종목을 삭제해도 메모가 남고, 같은 코드 종목을 다시 추가하면
        # 자동으로 다시 붙는다. 삭제된 종목의 메모는 목록에 빨간색으로 표시한다.
        self.stock_memos: dict[str, dict] = {}
        # 종목별 메모 모아보기 — 메모 있는 종목을 카드 리스트로. 창은 1개만 띄운다.
        self._memo_list_dialog: StockMemoListDialog | None = None
        # 자동 업데이트 체크 상태 — 하루 1회 체크(날짜) + 건너뛴 버전 기억
        self.update_last_check_date: date | None = None
        self.update_skipped_version: str | None = None
        self._update_signals = _UpdateCheckSignals()
        self._update_signals.done.connect(self._on_auto_check_done)

        # 설정 로드 실패 세션 표시. True 면 _save_config 이 저장을 통째로 거부한다.
        # (로드 실패 = 메모리가 빈 기본값 → 저장하면 원본을 빈 상태로 덮어쓴다)
        self.config_load_failed: bool = False
        self._config_warning: str | None = None   # 시작 직후 사용자에게 띄울 안내문

        self._load_config()
        # 로드 경로가 어디서 끝났든(최초 실행·정상 로드·로드 실패) 계좌 불변식을
        # 한 번 세운다 — 계좌 최소 1개, 모든 보유분의 소속이 실재하는 계좌, uid 유일.
        self._reconcile_accounts()

        self.fx_timer = QTimer(self)
        self.fx_timer.timeout.connect(self._fetch_usd_krw_rate)

        # UI
        self.popover = Popover()
        self.menubar = MenuBarIcon(app, parent=self)
        self._build_tray_menu()

        # 시그널 연결
        self.menubar.toggle_popover_requested.connect(self._on_toggle_popover)
        self.menubar.context_menu_requested.connect(self._on_tray_context_menu)
        self.popover.toggle_assets_requested.connect(self._toggle_assets_hidden)
        self.popover.context_menu_requested.connect(self._on_tray_context_menu)
        self.popover.buy_requested.connect(self._on_buy_request)
        self.popover.edit_requested.connect(self._on_edit_request)
        self.popover.memo_requested.connect(self.open_stock_memo_dialog)
        self.popover.delete_requested.connect(self._on_delete_request)
        self.popover.manage_watch_requested.connect(self.open_manage_watch_dialog)
        self.popover.market_filter_changed.connect(self._on_market_filter_changed)
        self.popover.account_filter_changed.connect(self._on_account_filter_changed)
        self.popover.manage_accounts_requested.connect(
            lambda _pos: self.open_account_dialog()
        )
        self.popover.opacity_changed.connect(self._on_opacity_changed)
        self.popover.height_changed.connect(self._on_height_changed)
        self.popover.position_offset_changed.connect(self._on_position_offset_changed)
        self.popover.pinned_changed.connect(self._on_pinned_changed)
        self.popover.closed_by_user.connect(self._on_popover_closed_by_user)
        self.popover.detach_requested.connect(self._detach_view)

        # 로드한 자산 숨김 / 팝오버 투명도 상태를 팝오버에 한 번 주입
        self.popover.set_assets_hidden(self.assets_hidden)
        self.popover.set_us_return_basis(self.us_return_basis)
        self.tray_assets_action.setText(_checkmark_text(_LABEL_ASSETS_HIDDEN, self.assets_hidden))
        self.popover.set_opacity(self.popover_opacity)
        self.popover.set_preferred_height(self.popover_height)
        self.popover.set_position_offset(self.popover_offset)
        self.popover.set_pinned(self.pinned)
        self.popover.set_market_filter(self.market_filter)
        self.popover.set_accounts(self.accounts)
        self.popover.set_account_filter(self.account_filter)
        # 확대 일봉 팝업 이동평균선 설정 — 공유 dict 참조를 주입(이후 제자리 갱신 반영)
        self.popover.set_watch_ma(self.watch_ma)
        self.popover.set_pin_controller(self.watch_pin_controller)

        # 초기 데이터 푸시
        self._sync_popover_stocks()
        self._sync_popover_watchlist()
        self._recompute_summary()

        # 저장된 분리 상태 복원 — 메인 호스팅 뷰는 즉시 줄이고 분리 창은 잠시 뒤 생성.
        self._apply_restored_detach()

        # 종목별 폴링 시작
        for i, s in enumerate(self.stocks):
            self._spawn_fetcher(s, stagger_idx=i)
        # 관심종목 일봉 폴링 시작
        for i, w in enumerate(self.watchlist):
            self._spawn_watch_fetcher(w, stagger_idx=i)
        self._sync_fx_timer()

        # 시작 직후 — 설정 로드 문제 안내 (있을 때만)
        QTimer.singleShot(_PREV_ERROR_CHECK_DELAY_MS, self._show_config_warning)
        # 시작 직후 — 이전 업데이트 실패 로그 / 직전 업데이트 완료 여부 안내
        QTimer.singleShot(_PREV_ERROR_CHECK_DELAY_MS, self._check_previous_update_error)
        QTimer.singleShot(_PREV_ERROR_CHECK_DELAY_MS, self._check_update_completed)
        # 시작 5초 뒤 — 자동 업데이트 체크 (오늘 체크 여부/can_self_update 검사 후 실제 호출)
        QTimer.singleShot(_AUTO_CHECK_STARTUP_DELAY_MS, self._maybe_run_auto_update_check)

        # 시작 시 위젯(팝오버) 즉시 표시 — 트레이 아이콘 geometry 가 잡힌 뒤에
        # 띄워야 "아이콘 바로 밑" 위치로 정확히 뜬다 (준비 전이면 화면 우상단
        # 추정 위치로 폴백돼 어긋남).
        QTimer.singleShot(300, self._show_popover_initial)

        # 종목 검색 중간(substring) 보강용 로컬 인덱스 — 백그라운드 1회 수집
        stock_index.start_background_refresh()

    # ── 트레이 아이콘 우클릭 컨텍스트 메뉴 ────────────────────────────────
    def _build_tray_menu(self):
        """메뉴바 아이콘 우클릭 컨텍스트 메뉴 — 종목 추가/관리, Excel,
        자산 숨김, 도움말, 재시작, 종료. 메뉴바 전용 앱(LSUIElement)이라 상단
        네이티브 메뉴바가 없으므로, 모든 메뉴 액션의 단일 진입점이다.
        """
        menu = QMenu()
        menu.addAction("종목 추가", self.open_add_dialog)
        menu.addAction("종목 관리", self.open_manage_dialog)
        menu.addAction("계좌 관리", self.open_account_dialog)
        menu.addSeparator()
        menu.addAction("관심종목 추가", self.open_add_watch_dialog)
        menu.addAction("관심종목 관리", self.open_manage_watch_dialog)
        menu.addSeparator()
        menu.addAction("메모장", self.open_memo_dialog)
        menu.addAction("종목별 메모", self.open_stock_memo_list_dialog)
        menu.addSeparator()
        self.tray_assets_action = menu.addAction(
            _LABEL_ASSETS_HIDDEN, self._toggle_assets_hidden
        )
        self.tray_us_basis_action = menu.addAction(
            self._us_basis_text(), self.toggle_us_return_basis
        )
        self.tray_us_name_action = menu.addAction(
            self._us_name_text(), self.toggle_us_name_mode
        )
        if autostart_supported():
            self.autostart_action = menu.addAction(
                _checkmark_text(_LABEL_AUTOSTART, is_autostart_enabled()),
                self.toggle_autostart,
            )
        menu.addSeparator()
        menu.addAction("Excel 내보내기", self.open_export_dialog)
        menu.addAction("Excel 가져오기", self.open_import_dialog)
        menu.addSeparator()
        menu.addAction("도움말", self.open_help_dialog)
        menu.addSeparator()
        menu.addAction("재시작", self.restart_app)
        menu.addAction("종료", self.app.quit)
        self.tray_menu = menu

    def _on_tray_context_menu(self, anchor_pos):
        # 우클릭 메뉴는 팝오버 표시 상태를 바꾸지 않는다. 팝오버 닫기는
        # 아이콘 좌클릭 토글, ESC, 비고정 상태의 앱 비활성화 경로에서 처리한다.
        self.tray_menu.popup(anchor_pos)

    # ── 앱 inactive 트랜지션 ──────────────────────────────────────────────
    # 외부 클릭 등으로 앱이 비활성화되면 NSPanel 이 Cocoa 레벨에서 자동으로
    # 숨겨진다. 그때 우리의 _popover_shown 플래그를 False 로 맞춰, 다음 트레이
    # 클릭이 "열기" 로 동작하게 한다. 시그널과 eventFilter 두 경로 모두에서
    # 처리한다 (belt-and-suspenders) — macOS/Qt 버전에 따라 한쪽만 발화하는
    # 경우가 있어 한쪽이라도 잡히면 상태가 어긋나지 않게 한다.
    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.ApplicationDeactivate:
            self._on_app_deactivated()
        return False

    def _on_app_state_changed(self, state):
        if state == Qt.ApplicationState.ApplicationInactive:
            self._on_app_deactivated()

    def _on_app_deactivated(self):
        """앱 비활성화(외부 클릭 등) → 고정 안 된 창을 숨긴다. 메인/분리 창은 각자
        자기 핀 상태를 따른다 (둘 다 핀 해제면 둘 다 숨김, 핀 된 창은 유지)."""
        if self.detached_window is not None and not self.detached_pinned:
            self.detached_window.hide()
        if self.pinned:
            return
        self.popover.hide()
        self._popover_shown = False

    # ── 팝오버 표시/숨김 ──────────────────────────────────────────────────
    # 분리 상태여도 아이콘 토글/명시적 닫기는 메인+분리 두 창을 한 단위로 함께
    # 표시/숨김한다. 한 창만 보고 싶으면 합치기(도킹)로 한 창으로 만든다.
    def _show_popover(self, anchor_pos, anchor_w):
        self.popover.show_below(anchor_pos, anchor_w)
        self.popover.raise_()
        self.popover.activateWindow()
        if self.detached_window is not None:
            self.detached_window.show_at(self._detached_show_pos())
        self._popover_shown = True

    def _hide_popover(self):
        """명시적 닫기(아이콘 토글/ESC) — 핀과 무관하게 메인+분리 모두 숨긴다."""
        self.popover.hide()
        if self.detached_window is not None:
            self.detached_window.hide()
        self._popover_shown = False

    def _show_popover_initial(self, attempts: int = 0):
        """앱 시작 직후 팝오버 자동 표시. 트레이 아이콘 geometry 가 잡힐 때까지
        잠깐 기다렸다 띄워, 저장된 offset 이 없으면 아이콘 바로 밑에 뜨게 한다.
        (geometry 가 끝내 안 잡히면 최대 ~2초 뒤 추정 위치로라도 표시.)"""
        geo = self.menubar.tray.geometry()
        if (geo.width() <= 0 or geo.height() <= 0) and attempts < 20:
            QTimer.singleShot(100, lambda: self._show_popover_initial(attempts + 1))
            return
        anchor_pos, anchor_w = self.menubar._anchor_position()
        self._show_popover(anchor_pos, anchor_w)

    def _on_popover_closed_by_user(self):
        # ESC 등으로 메인을 직접 닫음 → 분리 창도 함께 숨긴다 (두 창은 한 단위).
        if self.detached_window is not None:
            self.detached_window.hide()
        self._popover_shown = False

    # ── 팝오버 토글 ───────────────────────────────────────────────────────
    def _on_toggle_popover(self, anchor_pos, anchor_w):
        if self._popover_shown:
            self._hide_popover()
        else:
            self._show_popover(anchor_pos, anchor_w)

    # ── 폴링 워커 관리 ─────────────────────────────────────────────────────
    # 폴러는 보유 항목이 아니라 code 당 1개다. 시세는 시장 데이터라 계좌와 무관하고,
    # 계좌마다 폴러를 띄우면 같은 종목을 중복 조회해 API 호출만 늘어난다. 대신
    # 받은 시세는 팝오버가 code → 행 역인덱스로 모든 보유 행에 뿌린다.
    def _spawn_fetcher(self, stock: dict, stagger_idx: int = 0):
        code = stock["code"]
        if code in self.fetchers:
            return          # 다른 계좌가 이미 같은 종목을 폴링 중
        f = StockFetcher(stock, stagger_idx, parent=self)
        f.price_updated.connect(self._on_price_updated)
        f.minute_updated.connect(self._on_minute_updated)
        f.daily_updated.connect(self._on_daily_updated)
        self.fetchers[code] = f

    def _kill_fetcher(self, code: str):
        """폴러를 조건 없이 정지한다 (전체 교체 등 확실히 비울 때만).
        종목 하나를 지운 뒤라면 _prune_fetchers() 를 써야 한다."""
        f = self.fetchers.pop(code, None)
        if f:
            f.stop()
            f.deleteLater()
        self.last_price_result.pop(code, None)
        self.last_minute_data.pop(code, None)
        self.last_daily_data.pop(code, None)

    def _prune_fetchers(self):
        """보유 목록에 더 이상 없는 종목의 폴러를 정지한다.

        계좌1 삼성전자를 지워도 계좌2 가 같은 종목을 들고 있으면 시세는 여전히
        필요하다 — 그래서 '삭제한 종목의 폴러를 끈다'가 아니라 '아무도 안 쓰는
        폴러를 끈다'로 판단한다. self.stocks 를 갱신한 뒤에 호출할 것.
        """
        live = {s.get("code") for s in self.stocks}
        for code in [c for c in self.fetchers if c not in live]:
            self._kill_fetcher(code)
            self.current_prices.pop(code, None)

    # ── 뷰별 대상 창 라우팅 ────────────────────────────────────────────────
    # 보유/관심 데이터는 그 뷰를 호스팅 중인 창(메인 팝오버 또는 분리 창)으로 보낸다.
    def _holdings_window(self) -> "Popover":
        if self.detached_view == "holdings" and self.detached_window is not None:
            return self.detached_window
        return self.popover

    def _watch_window(self) -> "Popover":
        if self.detached_view == "watch" and self.detached_window is not None:
            return self.detached_window
        return self.popover

    def _all_windows(self) -> list:
        wins = [self.popover]
        if self.detached_window is not None:
            wins.append(self.detached_window)
        return wins

    def _on_price_updated(self, code: str, result: dict):
        # stocks 의 name 도 동기화 (네이버에서 이름 받아오면). 같은 종목을 여러
        # 계좌가 보유할 수 있으므로 첫 항목에서 멈추지 않고 전부 갱신한다.
        for s in self.stocks:
            if s["code"] == code:
                s["name"] = result["name"]
        self.current_prices[code] = float(result["price"])
        self.last_price_result[code] = result
        self._holdings_window().update_stock_price(code, result)
        self._recompute_summary()

    def _on_minute_updated(self, code: str, prices: list, open_price: float):
        self.last_minute_data[code] = (prices, open_price)
        self.last_daily_data.pop(code, None)
        self._holdings_window().update_stock_minute(code, prices, open_price)

    def _on_daily_updated(self, code: str, candles: list):
        self.last_daily_data[code] = candles
        self.last_minute_data.pop(code, None)
        self._holdings_window().update_stock_daily(code, candles)

    # ── 관심종목 폴링 워커 관리 ─────────────────────────────────────────────
    def _spawn_watch_fetcher(self, item: dict, stagger_idx: int = 0):
        code = item["code"]
        f = WatchFetcher(item, stagger_idx, parent=self, ma_settings=self.watch_ma)
        f.price_updated.connect(self._on_watch_price_updated)
        f.daily_updated.connect(self._on_watch_daily_updated)
        self.watch_fetchers[code] = f

    def _kill_watch_fetcher(self, code: str):
        f = self.watch_fetchers.pop(code, None)
        if f:
            f.stop()
            f.deleteLater()

    def _on_watch_price_updated(self, code: str, result: dict):
        for w in self.watchlist:
            if w["code"] == code:
                w["name"] = result["name"]
                break
        self.last_watch_price[code] = result
        self._watch_window().update_watch_price(code, result)

    def _on_watch_daily_updated(self, code: str, candles: list):
        self.last_watch_daily[code] = candles
        self._watch_window().update_watch_daily(code, candles)

    def _toggle_assets_hidden(self):
        """자산 숨김 토글 — 우클릭 메뉴 / 팝오버 상단 카드 클릭 양쪽에서 호출.
        팝오버와 메뉴 체크 상태를 함께 동기화하고 설정에 저장한다."""
        self.assets_hidden = not self.assets_hidden
        for win in self._all_windows():
            win.set_assets_hidden(self.assets_hidden)
        self.tray_assets_action.setText(_checkmark_text(_LABEL_ASSETS_HIDDEN, self.assets_hidden))
        self._save_config()

    def _us_basis_text(self) -> str:
        label = "달러" if self.us_return_basis == "usd" else "원화"
        return f"미국 수익률 기준: {label}"

    def toggle_us_return_basis(self):
        """미국 주식 상세의 수익률(%)을 원화 기준(환율 포함) ↔ 달러 기준(주가만) 전환."""
        self.us_return_basis = "usd" if self.us_return_basis == "krw" else "krw"
        for win in self._all_windows():
            win.set_us_return_basis(self.us_return_basis)
        self.tray_us_basis_action.setText(self._us_basis_text())
        self._save_config()

    def _us_name_text(self) -> str:
        label = "티커" if get_us_name_mode() == "ticker" else "이름"
        return f"미국 종목 표시: {label}"

    def toggle_us_name_mode(self):
        """미국 종목 이름을 풀네임 ↔ 티커로 전환. 팝오버·분리 창의 행에 바로 반영."""
        set_us_name_mode("name" if get_us_name_mode() == "ticker" else "ticker")
        for win in self._all_windows():
            win.refresh_names()
        self.tray_us_name_action.setText(self._us_name_text())
        self._save_config()

    def toggle_autostart(self):
        """로그인 시 자동 실행 등록/해제 (LaunchAgent). 실제 반영된 상태로
        라벨의 ✓ 체크를 동기화한다 (plist 쓰기 실패 시 원복)."""
        applied = set_autostart(not is_autostart_enabled())
        self.autostart_action.setText(_checkmark_text(_LABEL_AUTOSTART, applied))

    def _on_opacity_changed(self, opacity: float):
        self.popover_opacity = opacity
        # 메모창도 같은 투명도를 따른다 (열려 있을 때만 실시간 반영).
        if self._memo_dialog is not None and self._memo_dialog.isVisible():
            self._memo_dialog.set_opacity(opacity)
        for dlg in self._stock_memo_dialogs.values():
            if dlg is not None and dlg.isVisible():
                dlg.set_opacity(opacity)
        if self._memo_list_dialog is not None and self._memo_list_dialog.isVisible():
            self._memo_list_dialog.set_opacity(opacity)
        self._save_config()

    def _on_height_changed(self, height: int):
        self.popover_height = height
        self._save_config()

    def _on_position_offset_changed(self, x: int, y: int):
        self.popover_offset = [int(x), int(y)]
        self._save_config()

    def _on_pinned_changed(self, pinned: bool):
        self.pinned = bool(pinned)
        if self.pinned and self.popover.isVisible():
            self._popover_shown = True
        self._save_config()

    # ── 분리 / 도킹 (탭을 독립 창으로 분리, 다시 합치기) ─────────────────────
    def _wire_detached_window(self, win):
        """분리 창의 시그널을 매니저 슬롯에 연결한다. buy/edit/delete/assets 는 메인과
        동일(code-keyed/전역), 투명도·필터·고정·지오메트리·도킹은 분리 전용 슬롯."""
        win.toggle_assets_requested.connect(self._toggle_assets_hidden)
        win.context_menu_requested.connect(self._on_tray_context_menu)
        win.buy_requested.connect(self._on_buy_request)
        win.edit_requested.connect(self._on_edit_request)
        win.memo_requested.connect(self.open_stock_memo_dialog)
        win.delete_requested.connect(self._on_delete_request)
        win.manage_watch_requested.connect(self.open_manage_watch_dialog)
        win.market_filter_changed.connect(self._on_detached_market_filter_changed)
        win.account_filter_changed.connect(self._on_detached_account_filter_changed)
        win.manage_accounts_requested.connect(lambda _pos: self.open_account_dialog())
        win.opacity_changed.connect(self._on_detached_opacity_changed)
        win.height_changed.connect(self._on_detached_height_changed)
        win.pinned_changed.connect(self._on_detached_pinned_changed)
        win.dock_requested.connect(self._dock_view)
        win.detached_geometry_changed.connect(self._on_detached_geometry_changed)

    def _detached_show_pos(self, drop_pos=None):
        """분리 창 표시 좌표. 저장값 우선, 없으면 드롭 위치(살짝 보정), 그것도 없으면
        메인 팝오버 오른쪽에 나란히."""
        if self.detached_pos and len(self.detached_pos) == 2:
            return QPoint(int(self.detached_pos[0]), int(self.detached_pos[1]))
        if drop_pos is not None:
            # 커서가 탭 근처에 오도록 살짝 좌상향 보정
            return QPoint(drop_pos.x() - 30, drop_pos.y() - 10)
        g = self.popover.frameGeometry()
        return QPoint(g.right() + 12, g.top())

    def _detach_view(self, view: str, drop_pos=None):
        """뷰(보유/관심)를 메인 팝오버에서 떼어 독립 창으로 분리한다 (드래그 경로).
        한쪽만 분리 정책 — 이미 분리된 뷰가 있으면 무시한다."""
        if view not in ("holdings", "watch") or self.detached_view is not None:
            return
        other = "watch" if view == "holdings" else "holdings"
        # 새로 분리할 때는 저장된 위치를 비워 드롭 위치에 뜨게 한다.
        self.detached_pos = None
        self.popover.set_hosted_views([other])
        self._create_detached_window(view, drop_pos)

    def _create_detached_window(self, view: str, drop_pos=None):
        """분리 창을 실제로 생성·배선·표시한다 (드래그 분리 / 시작 시 복원 공용)."""
        self.detached_view = view
        if not self.detached_market_filter:
            self.detached_market_filter = self.market_filter
        win = Popover(detached=True, hosted_views=[view])
        self.detached_window = win
        self._wire_detached_window(win)

        # 현재 전역/표시 상태 주입
        win.set_assets_hidden(self.assets_hidden)
        win.set_us_return_basis(self.us_return_basis)
        win.set_usd_krw_rate(self.usd_krw_rate)
        win.set_watch_ma(self.watch_ma)
        win.set_pin_controller(self.watch_pin_controller)
        win.set_market_filter(self.detached_market_filter)
        win.set_accounts(self.accounts)
        win.set_account_filter(self.detached_account_filter)
        win.set_opacity(self.detached_opacity)
        if self.detached_height is not None:
            win.set_preferred_height(self.detached_height)

        # 데이터 주입 — 라우팅 헬퍼가 보유/관심을 각자의 창으로 보낸다(+캐시 재생).
        self._sync_popover_stocks()
        self._sync_popover_watchlist()
        self._recompute_summary()

        # 고정 상태는 show 전에 적용해 플래그 재설정 깜빡임을 줄인다 (기본은 핀 On).
        if win.is_pinned() != self.detached_pinned:
            win.set_pinned(self.detached_pinned)
        pos = self._detached_show_pos(drop_pos)
        win.show_at(pos)
        # 위치/높이를 즉시 저장해 이동 전에 종료해도 복원되게 한다.
        self.detached_pos = [win.x(), win.y()]
        self.detached_height = win.height()
        self._save_config()

    def _apply_restored_detach(self):
        """시작 시 저장된 분리 상태를 복원한다. 메인 호스팅 뷰는 즉시 줄여(탭 깜빡임
        방지) 두고, 분리 창 생성·표시는 트레이 준비 시점(팝오버 표시 직후)으로 미룬다."""
        view = self.detached_view
        if view not in ("holdings", "watch"):
            self.detached_view = None
            return
        other = "watch" if view == "holdings" else "holdings"
        self.popover.set_hosted_views([other])
        # detached_view 는 창이 실제로 만들어질 때 _create_detached_window 에서 다시 세팅.
        self.detached_view = None
        QTimer.singleShot(320, lambda v=view: self._create_detached_window(v))

    def _dock_view(self):
        """분리 창을 메인 팝오버로 다시 합친다."""
        if self.detached_window is None or self.detached_view is None:
            return
        redocked = self.detached_view
        win = self.detached_window
        self.detached_pos = [win.x(), win.y()]
        self.detached_height = win.height()
        win.hide()
        win.deleteLater()
        self.detached_window = None
        self.detached_view = None
        # 메인이 두 뷰를 다시 호스팅하고, 재결합한 뷰를 활성 탭으로 둔다.
        self.popover.set_hosted_views(["holdings", "watch"], active=redocked)
        self._sync_popover_stocks()
        self._sync_popover_watchlist()
        self._recompute_summary()
        self._save_config()

    def _on_detached_opacity_changed(self, opacity: float):
        self.detached_opacity = opacity
        self._save_config()

    def _on_detached_height_changed(self, height: int):
        self.detached_height = height
        self._save_config()

    def _on_detached_pinned_changed(self, pinned: bool):
        self.detached_pinned = bool(pinned)
        self._save_config()

    def _on_detached_geometry_changed(self, x: int, y: int, w: int, h: int):
        self.detached_pos = [int(x), int(y)]
        self.detached_height = int(h)
        self._save_config()

    def _reapply_cached_data(self, win=None):
        """set_stocks() 이후 새로 만들어진 보유 행에 캐시된 가격/차트를 즉시 다시
        넣어 차트가 비어 보이는 시간을 없앤다. win 미지정 시 보유 호스팅 창."""
        win = win or self._holdings_window()
        for code, result in self.last_price_result.items():
            win.update_stock_price(code, result)
        for code, (prices, open_price) in self.last_minute_data.items():
            win.update_stock_minute(code, prices, open_price)
        for code, candles in self.last_daily_data.items():
            win.update_stock_daily(code, candles)

    def _reapply_watch_cached_data(self, win=None):
        """관심 행에 캐시된 시세/일봉을 즉시 다시 넣는다 (분리/도킹 직후 '─' 깜빡임 제거)."""
        win = win or self._watch_window()
        for code, result in self.last_watch_price.items():
            win.update_watch_price(code, result)
        for code, candles in self.last_watch_daily.items():
            win.update_watch_daily(code, candles)

    def _sync_popover_watchlist(self):
        win = self._watch_window()
        win.set_watch_tags(self.watch_tags)
        win.set_watchlist(self.watchlist)
        self._reapply_watch_cached_data(win)

    def _sync_popover_stocks(self):
        win = self._holdings_window()
        win.set_stocks(self.stocks)
        self._reapply_cached_data(win)

    # ── 포트폴리오 요약 재계산 ───────────────────────────────────────────
    def _recompute_summary(self):
        win = self._holdings_window()
        if not self.stocks:
            win.update_summary(0, 0)
            return
        # 요약은 지금 화면에 보이는 것의 합이어야 한다 — 시장 필터와 계좌 필터를
        # 모두 통과한 종목만 더한다 (팝오버가 행을 거르는 기준과 같다).
        market = self._holdings_filter()
        account = self._holdings_account_filter()
        stocks = [
            s for s in self.stocks
            if self._matches_filter(s, market) and stock_in_account(s, account)
        ]
        totals = portfolio_totals(
            stocks,
            current_prices=self.current_prices,
            usd_krw_rate=self.usd_krw_rate,
        )
        win.update_summary(totals["total_invest"], totals["total_eval"])

    def _holdings_filter(self) -> str:
        """보유 뷰를 호스팅 중인 창의 시장 필터 (요약 계산 기준)."""
        return self.detached_market_filter if self.detached_view == "holdings" else self.market_filter

    def _holdings_account_filter(self) -> str:
        """보유 뷰를 호스팅 중인 창의 계좌 필터 (요약 계산 기준)."""
        return (self.detached_account_filter if self.detached_view == "holdings"
                else self.account_filter)

    def _matches_filter(self, stock: dict, market: str) -> bool:
        if market == "ALL":
            return True
        return ("US" if is_us_stock(stock) else "KR") == market

    def _matches_market_filter(self, stock: dict) -> bool:
        return self._matches_filter(stock, self.market_filter)

    def _on_market_filter_changed(self, market: str):
        """메인 팝오버의 시장 필터 변경 — 메인이 호스팅 중인 뷰만 다시 렌더한다.
        (분리 창은 자기 필터를 따로 가진다.)"""
        self.market_filter = market if market in {"ALL", "KR", "US"} else "ALL"
        if self.detached_view != "holdings":   # 메인이 보유를 호스팅
            self._sync_popover_stocks()
            self._recompute_summary()
        if self.detached_view != "watch":      # 메인이 관심을 호스팅
            self._sync_popover_watchlist()
        self._save_config()

    def _on_detached_market_filter_changed(self, market: str):
        """분리 창의 시장 필터 변경 — 분리 창이 호스팅 중인 뷰만 다시 렌더한다."""
        self.detached_market_filter = market if market in {"ALL", "KR", "US"} else "ALL"
        if self.detached_view == "holdings":
            self._sync_popover_stocks()
            self._recompute_summary()
        elif self.detached_view == "watch":
            self._sync_popover_watchlist()
        self._save_config()

    # ── 계좌 필터 ─────────────────────────────────────────────────────────
    # 팝오버가 행 거르기와 버튼 상태는 이미 자기 안에서 처리했으므로, 매니저는
    # 선택값을 기억하고 요약만 다시 계산하면 된다.
    def _on_account_filter_changed(self, account_id: str):
        self.account_filter = normalize_account_filter(account_id, self.accounts)
        if self.detached_view != "holdings":   # 메인이 보유를 호스팅
            self._recompute_summary()
        self._save_config()

    def _on_detached_account_filter_changed(self, account_id: str):
        self.detached_account_filter = normalize_account_filter(account_id, self.accounts)
        if self.detached_view == "holdings":
            self._recompute_summary()
        self._save_config()

    def _sync_accounts_to_windows(self):
        """계좌 목록/선택을 두 창에 다시 밀어 넣는다 (계좌 추가·이름 변경·삭제 후)."""
        self.popover.set_accounts(self.accounts)
        self.popover.set_account_filter(self.account_filter)
        if self.detached_window is not None:
            self.detached_window.set_accounts(self.accounts)
            self.detached_window.set_account_filter(self.detached_account_filter)

    def _fetch_usd_krw_rate(self):
        result = fetch_usd_krw_rate()
        if not result:
            return
        self.usd_krw_rate = float(result["rate"])
        for win in self._all_windows():
            win.set_usd_krw_rate(self.usd_krw_rate)
        self._recompute_summary()

    def _sync_fx_timer(self):
        if any(is_us_stock(s) for s in self.stocks):
            if not self.fx_timer.isActive():
                self.fx_timer.start(60_000)
            if self.usd_krw_rate is None:
                self._fetch_usd_krw_rate()
        else:
            self.fx_timer.stop()
            self.usd_krw_rate = None
            for win in self._all_windows():
                win.set_usd_krw_rate(None)

    # ── 설정 파일 ──────────────────────────────────────────────────────────
    def _load_config(self):
        try:
            data, warning = read_config()
        except ConfigLoadError as e:
            # 파일은 있는데 못 읽었다 → 이 세션은 저장 금지. 그냥 진행하면 5초 뒤
            # 자동 업데이트 체크의 저장이 빈 상태를 원본에 확정시켜 버린다.
            self.config_load_failed = True
            self._config_warning = (
                "보유 종목 설정을 읽지 못했습니다.\n\n"
                f"원인: {e}\n\n"
                "데이터 보호를 위해 이번 실행에서는 아무것도 저장하지 않습니다.\n"
                "앱을 종료한 뒤 아래 파일을 확인해주세요.\n\n"
                f"{CONFIG_FILE}"
            )
            # 로그는 ASCII 로만 — Windows 쪽과 같은 이유(콘솔 인코딩)로 통일한다.
            print(f"[load] config load failed, skipping all saves this session: {e}")
            return
        if warning:
            self._config_warning = warning
            print(f"[load] {warning}")
        if data is None:
            return          # 최초 실행 — 실패가 아니므로 저장은 정상 동작해야 한다
        # 정상 로드된 내용만 세대 백업 대상이다 (빈 상태를 백업하면 안전망이 무의미)
        rotate_daily_backup()

        if isinstance(data, list):
            self.stocks = normalize_stocks_schema(data)
        elif isinstance(data, dict):
            self.stocks = normalize_stocks_schema(data.get("stocks", []) or [])
            # 계좌 목록/선택은 원문 그대로 받아 두고, 실재 검증과 기본 계좌 생성은
            # 로드가 끝난 뒤 _reconcile_accounts() 가 한 번에 처리한다.
            self.accounts = data.get("accounts") or []
            self.account_filter = data.get("selected_account") or ACCOUNT_FILTER_ALL
            self.watchlist = normalize_watchlist_schema(data.get("watchlist", []) or [])
            self.watch_tags = normalize_tags(data.get("watch_tags", []) or [])
            prune_watch_tags(self.watchlist, self.watch_tags)
            # 이동평균선 등 표시 설정 — 공유 dict 를 제자리 갱신(참조 유지).
            # popup_months 만 정수(1~6)로, 나머지 키는 불리언으로 받는다.
            ma = data.get("watch_ma")
            if isinstance(ma, dict):
                for k in ("ma5", "ma20", "ma60", "show_name", "axis_date", "axis_price", "show_volume"):
                    if k in ma:
                        self.watch_ma[k] = bool(ma[k])
                pm = ma.get("popup_months")
                if isinstance(pm, (int, float)):
                    self.watch_ma["popup_months"] = max(3, min(60, int(pm)))
                cu = ma.get("candle_unit")
                if cu in ("day", "week", "month"):
                    self.watch_ma["candle_unit"] = cu
            master = data.get("master") or {}
            self.master_visible = bool(master.get("visible", True))
            pos = master.get("pos")
            if isinstance(pos, list) and len(pos) == 2:
                try:
                    self.master_pos = [int(pos[0]), int(pos[1])]
                except (TypeError, ValueError):
                    self.master_pos = None
            self.assets_hidden = bool(data.get("assets_hidden", False))
            self.us_return_basis = "usd" if data.get("us_return_basis") == "usd" else "krw"
            set_us_name_mode(data.get("us_name_mode", "name"))
            self.memo = normalize_memo(data.get("memo"))
            self.stock_memos = normalize_stock_memos(data.get("stock_memos"))
            try:
                opacity = float(data.get("popover_opacity", 1.0))
                self.popover_opacity = max(0.1, min(1.0, opacity))
            except (TypeError, ValueError):
                self.popover_opacity = 1.0
            try:
                height = data.get("popover_height")
                self.popover_height = (
                    max(Popover.MIN_H, int(height))
                    if height is not None else None
                )
            except (TypeError, ValueError):
                self.popover_height = None
            offset = data.get("popover_offset")
            if isinstance(offset, list) and len(offset) == 2:
                try:
                    self.popover_offset = [int(offset[0]), int(offset[1])]
                except (TypeError, ValueError):
                    self.popover_offset = None
            self.pinned = bool(data.get("pinned", False))
            # 분리(detach) 상태 복원 — 어느 뷰가 분리됐는지 + 그 창의 위치/높이/고정/투명도/필터
            det = normalize_detached(data.get("detached"))
            self.detached_view = det["view"]
            self.detached_pos = det["pos"]
            self.detached_height = det["height"]
            self.detached_pinned = det["pinned"]
            self.detached_opacity = det["opacity"]
            self.detached_market_filter = det["market_filter"]
            self.detached_account_filter = det["account_filter"]
            # 자동 업데이트 메타 — 오늘 체크했는지(날짜) + 건너뛴 버전
            upd = data.get("update") or {}
            last_date = upd.get("last_check_date")
            if isinstance(last_date, str):
                try:
                    self.update_last_check_date = date.fromisoformat(last_date)
                except ValueError:
                    self.update_last_check_date = None
            skipped = upd.get("skipped_version")
            if isinstance(skipped, str) and skipped:
                self.update_skipped_version = skipped
        self._migrate_legacy_stock_memos()

    def _migrate_legacy_stock_memos(self):
        """구버전: 종목 dict 안(stock["memo"])에 있던 메모를 코드별 저장소로 1회 이전.

        이전 후 종목 dict 에서 memo 키를 제거해 이중 저장을 막는다. 저장소에 이미
        같은 코드 항목이 있으면(신버전 우선) 건너뛴다. 마이그레이션 후 저장되면
        stocks.json 에는 더 이상 종목 안에 memo 가 남지 않는다."""
        for s in self.stocks:
            legacy = s.pop("memo", None)
            if legacy is None:
                continue
            code = s.get("code")
            if not code or code in self.stock_memos:
                continue
            base = normalize_memo(legacy)
            if not (base.get("text") or "").strip():
                continue
            base["name"] = s.get("name", "") or ""
            self.stock_memos[code] = base

    def _show_config_warning(self):
        """설정 로드에 문제가 있었으면 시작 직후 한 번 알린다."""
        if not self._config_warning:
            return
        msg, self._config_warning = self._config_warning, None
        notify(None, "설정 파일 오류", msg)

    def _account_snapshot(self) -> dict:
        """{uid: account_id} — 계좌 이동 전후를 비교하고 되돌리기 위한 스냅샷."""
        return {s["uid"]: s.get("account_id", "") for s in self.stocks}

    def _settle_account_moves(self, before: dict) -> bool:
        """계좌 이동 뒤 뒷정리 — 한 계좌에 같은 종목이 겹쳤으면 하나로 합친다.

        종목 추가는 (code, account_id) 중복을 막으므로 이 상황은 이동으로만 생긴다.
        되돌릴 수 없는 통합이라 먼저 물어보고, 취소하면 before 상태로 되돌린다.
        반환값은 이동을 확정했는지 여부.
        """
        seen: set = set()
        dups: list[dict] = []
        for s in self.stocks:
            key = (s.get("code"), s.get("account_id"))
            if key in seen:
                dups.append(s)
            else:
                seen.add(key)
        if not dups:
            return True

        names = {a.get("id"): a.get("name", "") for a in self.accounts}
        lines = "\n".join(
            f"• {s.get('name') or s['code']} ({names.get(s.get('account_id'), '')})"
            for s in dups
        )
        ret_ok = confirm(
            None, "보유분 합치기",
            "계좌를 옮기면서 같은 계좌에 같은 종목이 겹쳤습니다. 하나로 합칠까요?",
            ok_label="합치기",
            informative=(f"{lines}\n\n"
                         "평단가는 수량 가중평균으로 다시 계산되며 되돌릴 수 없습니다."),
            default_ok=True,
        )
        if not ret_ok:
            for s in self.stocks:
                s["account_id"] = before.get(s["uid"], s.get("account_id"))
            return False

        # 이번에 움직이지 않은 쪽을 흡수하는 쪽으로 삼는다 — 옮겨온 항목이 원래
        # 있던 항목에 흡수돼야 행이 엉뚱한 자리로 옮겨 가지 않는다.
        unmoved = {s["uid"] for s in self.stocks
                   if before.get(s["uid"]) == s.get("account_id")}
        self.stocks, _records = merge_account_duplicates(self.stocks,
                                                         preferred_uids=unmoved)
        return True

    def _reconcile_accounts(self):
        """계좌 불변식을 다시 세운다 — 보유 목록이 바뀐 뒤/저장 직전에 호출.

        메모리만 만지고 파일은 건드리지 않으므로 저장이 막힌 세션에서도 안전하다.
        idempotent 라 몇 번을 불러도 계좌 id 나 uid 가 갈리지 않는다.
        """
        self.accounts = ensure_accounts(self.stocks, self.accounts)
        # 계좌가 지워졌으면 필터를 '전체'로 되돌린다 (그대로 두면 빈 화면이 된다).
        self.account_filter = normalize_account_filter(self.account_filter, self.accounts)
        self.detached_account_filter = normalize_account_filter(
            self.detached_account_filter, self.accounts
        )

    def _save_config(self):
        # 계좌 정합은 저장 가드보다 먼저 — 파일을 만지지 않으므로 보호 대상이 아니고,
        # 로드 실패 세션에서도 메모리 상태는 일관되게 유지하는 편이 낫다.
        self._reconcile_accounts()
        # 로드에 실패한 세션은 메모리가 '빈 기본값'이다. 여기서 저장하면 원본이
        # 그 빈 상태로 덮여 영구 유실된다 — 위젯 위치를 잃는 편이 훨씬 낫다.
        if self.config_load_failed:
            print("[save] skipped: config load failed this session (protecting original file)")
            return
        # Windows 와 호환되는 스키마 — Mac 에서는 의미 없는 필드도 보존만 함
        self.stocks = normalize_stocks_schema(self.stocks)
        self.watchlist = normalize_watchlist_schema(self.watchlist)
        self.watch_tags = normalize_tags(self.watch_tags)
        self.memo = normalize_memo(self.memo)
        self.stock_memos = normalize_stock_memos(self.stock_memos)
        data = {
            "stocks": self.stocks,
            "accounts": self.accounts,
            "selected_account": self.account_filter,
            "watchlist": self.watchlist,
            "watch_tags": self.watch_tags,
            "watch_ma": self.watch_ma,
            "master": {
                "visible": self.master_visible,
                "pos": self.master_pos,
            },
            "assets_hidden": self.assets_hidden,
            "us_return_basis": self.us_return_basis,
            "us_name_mode": get_us_name_mode(),
            "popover_opacity": self.popover_opacity,
            "popover_height": self.popover_height,
            "popover_offset": self.popover_offset,
            "pinned": self.pinned,
            "memo": self.memo,
            "stock_memos": self.stock_memos,
            "detached": {
                "view": self.detached_view,
                "pos": self.detached_pos,
                "height": self.detached_height,
                "pinned": self.detached_pinned,
                "opacity": self.detached_opacity,
                "market_filter": self.detached_market_filter,
                "account_filter": self.detached_account_filter,
            },
        }
        upd: dict = {}
        if self.update_last_check_date is not None:
            upd["last_check_date"] = self.update_last_check_date.isoformat()
        if self.update_skipped_version is not None:
            upd["skipped_version"] = self.update_skipped_version
        if upd:
            data["update"] = upd
        try:
            write_config_atomic(data)
        except Exception as e:
            print(f"[save] 오류: {e}")

    # ── 계좌 관리 ──────────────────────────────────────────────────────────
    def open_account_dialog(self):
        """계좌 추가/수정/순서/삭제. 삭제 시 소속 종목 처리(이동 또는 함께 삭제)까지
        다이얼로그 안에서 끝나고, 여기서는 그 결과를 그대로 받아 반영한다."""
        dlg = AccountManagerDialog(
            accounts=copy.deepcopy(self.accounts),
            stocks=copy.deepcopy(self.stocks),
        )
        before = self._account_snapshot()
        if not dlg.exec():
            return
        self.accounts = dlg.get_accounts()
        self.stocks = normalize_stocks_schema(dlg.get_stocks())
        # 삭제된 계좌를 가리키던 필터를 '전체'로 되돌리고 고아 종목을 회수한다.
        self._reconcile_accounts()
        # '다른 계좌로 이동'을 골랐을 때 대상 계좌에 같은 종목이 이미 있으면 합친다.
        self._settle_account_moves(before)
        # 종목이 함께 삭제됐으면 아무도 안 쓰는 폴러를 정리한다.
        self._prune_fetchers()
        self._sync_fx_timer()
        self._save_config()
        self._sync_accounts_to_windows()
        self._sync_popover_stocks()
        self._recompute_summary()
        self._refresh_memo_list_if_open()

    def _default_account_for_add(self) -> str:
        """새 종목이 들어갈 기본 계좌 — 지금 보고 있는 계좌, '전체'면 첫 계좌."""
        current = self._holdings_account_filter()
        if any(a.get("id") == current for a in self.accounts):
            return current
        return self.accounts[0]["id"] if self.accounts else ""

    def _account_name(self, account_id: str) -> str:
        return next(
            (a.get("name", "") for a in self.accounts if a.get("id") == account_id), ""
        )

    # ── 종목 추가 ──────────────────────────────────────────────────────────
    def open_add_dialog(self):
        dlg = StockDialog(accounts=self.accounts,
                          default_account=self._default_account_for_add())
        if not dlg.exec():
            return
        d = dlg.get_data()
        code = d["code"]
        if not code:
            return
        # 계좌 행이 없었으면(계좌 1개) 기본 계좌를 여기서 채운다.
        account_id = d.get("account_id") or self._default_account_for_add()
        d["account_id"] = account_id
        # 중복은 계좌 안에서만 막는다 — 다른 계좌가 같은 종목을 각자 다른 평단가로
        # 들고 있는 것이 이 기능의 요점이다.
        if any(s["code"] == code and s.get("account_id") == account_id for s in self.stocks):
            where = ""
            if len(self.accounts) > 1:
                name = self._account_name(account_id)
                where = f" '{name}' 계좌에" if name else ""
            notify(None, "알림", f"'{code}'는 이미{where} 추가되어 있습니다.")
            return

        result = fetch_quote_for_stock(d)
        if not result:
            notify(
                None, "조회 실패",
                f"종목코드 '{code}'를 찾을 수 없습니다.\n코드를 다시 확인해 주세요."
            )
            return

        d["name"] = result["name"]
        self.stocks.append(d)
        self.current_prices[code] = float(result["price"])
        self._save_config()
        self._sync_fx_timer()

        # 팝오버 재구성 + 폴링 시작
        self._sync_popover_stocks()
        self._spawn_fetcher(d, stagger_idx=0)
        self._recompute_summary()

    # ── 관심종목 추가 ──────────────────────────────────────────────────────
    def open_add_watch_dialog(self):
        """관심종목 추가 — 보유와 독립. 평단가/수량 없이 코드·종목명만 받는다.
        같은 종목이 보유에 있어도 관심에 따로 추가할 수 있다(중복 검사는 관심목록 안에서만).
        표시(팝오버 관심 뷰)·일봉 폴러 연결은 Step 2b 에서."""
        dlg = StockDialog(watch_mode=True, tags=self.watch_tags)
        if not dlg.exec():
            return
        d = dlg.get_data()
        code = d["code"]
        if not code:
            return
        if any(w["code"] == code for w in self.watchlist):
            notify(None, "알림", f"'{code}'는 이미 관심종목에 있습니다.")
            return

        result = fetch_quote_for_stock(d)
        if not result:
            notify(
                None, "조회 실패",
                f"종목코드 '{code}'를 찾을 수 없습니다.\n코드를 다시 확인해 주세요."
            )
            return

        d["name"] = result["name"]
        self.watchlist.append(d)
        self._save_config()
        self._sync_popover_watchlist()
        self._spawn_watch_fetcher(d, stagger_idx=0)

    # ── 관심종목 일괄 관리 ──────────────────────────────────────────────────
    def open_manage_watch_dialog(self):
        """관심종목 일괄 관리 — 추가/삭제/표시 토글. 표시(팝오버 관심 뷰)·일봉
        폴러 갱신은 Step 2b 에서 연결한다."""
        dlg = ManageWatchlistDialog(
            watchlist=copy.deepcopy(self.watchlist),
            tags=copy.deepcopy(self.watch_tags),
            ma_settings=dict(self.watch_ma),
            holdings=copy.deepcopy(self.stocks),
        )
        if not dlg.exec():
            return
        old_codes = {w["code"] for w in self.watchlist}
        old_unit = self.watch_ma.get("candle_unit", "day")
        self.watchlist = normalize_watchlist_schema(dlg.get_watchlist())
        self.watch_tags = normalize_tags(dlg.get_tags())
        self.watch_ma.update(dlg.get_ma_settings())
        prune_watch_tags(self.watchlist, self.watch_tags)
        new_codes = {w["code"] for w in self.watchlist}
        if self.watch_ma.get("candle_unit", "day") != old_unit:
            # 봉주기 변경 → 모든 폴러를 새 단위·이력 길이로 재시작(캔들 데이터가 달라짐)
            for code in list(self.watch_fetchers):
                self._kill_watch_fetcher(code)
            for i, w in enumerate(self.watchlist):
                self._spawn_watch_fetcher(w, stagger_idx=i)
        else:
            # 삭제된 관심종목: 폴러 정지 / 추가된 관심종목: 폴러 시작
            for code in old_codes - new_codes:
                self._kill_watch_fetcher(code)
            added_idx = 0
            for w in self.watchlist:
                if w["code"] not in old_codes:
                    self._spawn_watch_fetcher(w, stagger_idx=added_idx)
                    added_idx += 1
        self._save_config()
        self._sync_popover_watchlist()

    # ── 종목 일괄 관리 ────────────────────────────────────────────────────
    def open_manage_dialog(self):
        current_prices = dict(self.current_prices)
        dlg = ManageStocksDialog(
            stocks=copy.deepcopy(self.stocks),
            current_prices=current_prices,
            usd_krw_rate=self.usd_krw_rate,
            accounts=copy.deepcopy(self.accounts),
            account_filter=self._holdings_account_filter(),
        )
        before = self._account_snapshot()
        if not dlg.exec():
            return
        new_stocks = dlg.get_stocks()
        new_stocks = normalize_stocks_schema(new_stocks)

        self.stocks = new_stocks
        # 표에서 계좌를 옮겼을 수 있으므로 소속을 다시 검증하고, 한 계좌에 같은
        # 종목이 겹쳤으면 합친다.
        self._reconcile_accounts()
        self._settle_account_moves(before)
        # 폴러 정리/시작은 '어떤 종목이 추가·삭제됐나'가 아니라 '지금 살아 있는
        # code 가 무엇인가'로 판단한다 — 같은 종목이 여러 계좌에 있을 수 있어서
        # 한쪽이 사라져도 폴러가 필요할 수 있다.
        self._prune_fetchers()
        added_idx = 0
        for s in self.stocks:
            if s["code"] not in self.fetchers:
                self._spawn_fetcher(s, stagger_idx=added_idx)
                added_idx += 1

        self._sync_fx_timer()
        self._save_config()
        self._sync_popover_stocks()
        self._recompute_summary()

    # ── 보유 항목 조회 ────────────────────────────────────────────────────
    def _holding(self, uid: str) -> dict | None:
        """uid 로 보유 항목을 찾는다. code 로 찾으면 같은 종목을 가진 다른 계좌의
        보유분을 집을 수 있어, 행에서 오는 요청은 항상 uid 로 받는다."""
        return next((s for s in self.stocks if s.get("uid") == uid), None)

    # ── 종목 행 우클릭: 추가 매수 ─────────────────────────────────────────
    def _on_buy_request(self, uid: str):
        target = self._holding(uid)
        if target is None:
            return

        code = target["code"]
        current_price = self.current_prices.get(code)
        if not current_price:
            result = fetch_quote_for_stock(target)
            if result:
                current_price = float(result["price"])
                self.current_prices[code] = current_price
                self.last_price_result[code] = result
                # 보유 뷰가 분리돼 있으면 그 행은 메인 팝오버가 아니라 분리 창에 있다.
                self._holdings_window().update_stock_price(code, result)
        if not current_price:
            notify(
                None,
                "현재가 없음",
                "현재가를 확인할 수 없어 예상 평단가를 계산할 수 없습니다.",
            )
            return
        if is_us_stock(target) and not self.usd_krw_rate:
            rate_result = fetch_usd_krw_rate()
            if rate_result:
                self.usd_krw_rate = float(rate_result["rate"])
                # 환율은 전역 상태라 두 창 모두에 반영한다 (_fetch_usd_krw_rate 와 동일).
                for win in self._all_windows():
                    win.set_usd_krw_rate(self.usd_krw_rate)

        dlg = BuyPreviewDialog(
            stock=copy.deepcopy(target),
            current_price=current_price,
            usd_krw_rate=self.usd_krw_rate,
        )
        if not dlg.exec():
            return

        updated = dlg.get_data()
        target["avg_price"] = updated["avg_price"]
        target["quantity"] = updated["quantity"]
        if "buy_exchange_rate" in updated:
            target["buy_exchange_rate"] = updated["buy_exchange_rate"]
        else:
            target.pop("buy_exchange_rate", None)
        self._save_config()
        self._sync_popover_stocks()
        self._recompute_summary()

    # ── 종목 행 우클릭: 수정 ──────────────────────────────────────────────
    def _on_edit_request(self, uid: str):
        target = self._holding(uid)
        if target is None:
            return
        before = self._account_snapshot()
        dlg = StockDialog(data=target, accounts=self.accounts)
        if not dlg.exec():
            return
        new = dlg.get_data()
        target["avg_price"] = new["avg_price"]
        target["quantity"]  = new["quantity"]
        # 계좌를 바꿨으면 그대로 계좌 간 이동이다 (uid 가 유지되므로 메모·설정은 그대로).
        if new.get("account_id"):
            target["account_id"] = new["account_id"]
        if "buy_exchange_rate" in new:
            target["buy_exchange_rate"] = new["buy_exchange_rate"]
        else:
            target.pop("buy_exchange_rate", None)
        # 옮긴 계좌에 같은 종목이 이미 있으면 합친다 (취소하면 계좌가 되돌아간다).
        self._settle_account_moves(before)
        self._save_config()
        self._sync_popover_stocks()
        self._recompute_summary()

    # ── 종목 행 우클릭: 삭제 ──────────────────────────────────────────────
    def _on_delete_request(self, uid: str):
        target = self._holding(uid)
        if target is None:
            return
        code = target["code"]
        name = target.get("name", code)
        if not confirm_delete(None, "삭제 확인", f"'{name}' 을(를) 삭제할까요?"):
            return
        self.stocks = [s for s in self.stocks if s.get("uid") != uid]
        # 메모창은 종목 단위라, 다른 계좌가 같은 종목을 아직 들고 있으면 열어 둔다.
        if not any(s["code"] == code for s in self.stocks):
            memo_dlg = self._stock_memo_dialogs.pop(code, None)
            if memo_dlg is not None:
                memo_dlg.close()
        self._prune_fetchers()
        self._sync_fx_timer()
        self._save_config()
        self._sync_popover_stocks()
        self._recompute_summary()
        self._refresh_memo_list_if_open()

    # ── Excel 내보내기 ────────────────────────────────────────────────────
    def open_export_dialog(self):
        if not self.stocks:
            notify(None, "알림", "내보낼 보유 종목이 없습니다.")
            return

        default_name = f"pinstock_holdings_{datetime.now().strftime('%Y%m%d')}.xlsx"
        path, _ = QFileDialog.getSaveFileName(
            None, "보유 종목 Excel로 내보내기",
            os.path.join(os.path.expanduser("~"), default_name),
            "Excel 파일 (*.xlsx)"
        )
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"

        try:
            export_stocks_to_excel(self.stocks, path, self.current_prices,
                                   self.usd_krw_rate, accounts=self.accounts)
        except ImportError:
            notify(
                None, "라이브러리 없음",
                "openpyxl 패키지가 필요합니다.\n\n터미널에서 다음을 실행하세요:\n    pip install openpyxl"
            )
            return
        except Exception as e:
            notify(None, "내보내기 실패", f"파일을 저장할 수 없습니다.\n\n{e}")
            return

        # 저장한 파일을 선택한 채로 Finder / 파일 탐색기를 띄운다. 창이 뜨는 것
        # 자체가 저장 완료 표시라 안내창은 띄우지 못했을 때만 보인다 — 모달 안내창이
        # 파일 관리자 창 뒤로 깔리면 앱이 멈춘 것처럼 보인다.
        if reveal_in_file_manager(path):
            return

        # 계좌를 나눠 쓰면 계좌마다 시트가 하나씩 더 들어간다
        sheets = ("\n(계좌별 시트 %d장 포함)" % len(self.accounts)
                  if len(self.accounts) > 1 else "")
        notify(
            None, "내보내기 완료",
            f"{len(self.stocks)}개 종목을 저장했습니다.{sheets}\n\n{path}"
        )

    @staticmethod
    def _holding_key(stock: dict) -> tuple:
        """병합 매칭 키. code 만 보면 다른 계좌의 같은 종목이 서로를 덮어쓴다."""
        return (stock.get("code", ""), stock.get("account_id", ""))

    def _merge_preview_text(self, imported: list[dict], accounts: list[dict],
                            created: list[dict]) -> str:
        """병합 결과 미리보기. 계좌를 나눠 쓰면 계좌별로 나눠 보여준다 — 어느 계좌가
        갱신되는지 모르면 덮어써도 되는 가져오기인지 판단할 수 없다."""
        existing_keys = {self._holding_key(s) for s in self.stocks}
        imported_keys = {self._holding_key(s) for s in imported}
        kept = len(existing_keys - imported_keys)

        if len(accounts) < 2:
            updated = len(imported_keys & existing_keys)
            return (f"• 갱신: {updated}개 (기존 종목 평단가/수량 업데이트)\n"
                    f"• 추가: {len(imported_keys - existing_keys)}개 (새 종목)\n"
                    f"• 유지: {kept}개 (Excel에 없는 기존 종목)\n")

        created_ids = {a["id"] for a in created}
        lines = []
        for acc in accounts:
            keys = {k for k in imported_keys if k[1] == acc["id"]}
            if not keys:
                continue
            updated = len(keys & existing_keys)
            added = len(keys - existing_keys)
            tag = " (새 계좌)" if acc["id"] in created_ids else ""
            lines.append(f"• {acc.get('name', '')}{tag}: 갱신 {updated} / 추가 {added}")
        body = "\n".join(lines) if lines else "• 반영할 종목이 없습니다."
        return body + f"\n\n• 유지: {kept}개 (Excel에 없는 기존 보유분)\n"

    # ── Excel 가져오기 ────────────────────────────────────────────────────
    def open_import_dialog(self):
        path, _ = QFileDialog.getOpenFileName(
            None, "Excel에서 보유 종목 가져오기",
            os.path.expanduser("~"),
            "Excel 파일 (*.xlsx)"
        )
        if not path:
            return

        try:
            imported, imported_accounts = import_stocks_from_excel(path)
        except ImportError:
            notify(
                None, "라이브러리 없음",
                "openpyxl 패키지가 필요합니다.\n\n터미널에서 다음을 실행하세요:\n    pip install openpyxl"
            )
            return
        except ValueError as e:
            notify(None, "가져오기 실패", str(e))
            return
        except Exception as e:
            notify(None, "가져오기 실패", f"파일을 읽을 수 없습니다.\n\n{e}")
            return

        mode_dlg = ImportModeDialog()
        if not mode_dlg.exec():
            return
        mode = mode_dlg.mode

        # 병합은 가져온 계좌를 기존 계좌에 이어 붙인다 (id → 이름 → 새로 만들기).
        # imported 는 지역 사본이라 여기서 소속을 고쳐도 취소하면 그대로 버려진다.
        merged_accounts, created_accounts = ([], [])
        if mode != "overwrite":
            merged_accounts, created_accounts = reconcile_imported_accounts(
                imported, imported_accounts, self.accounts,
                default_account_id=self._default_account_for_add(),
            )

        if mode == "overwrite":
            accs = ("\n계좌도 Excel 의 %d개 구성으로 교체됩니다."
                    % len(imported_accounts) if imported_accounts else "")
            msg = (
                f"덮어쓰기 모드입니다.\n\n"
                f"기존 {len(self.stocks)}개 종목이 모두 삭제되고\n"
                f"Excel의 {len(imported)}개 종목으로 교체됩니다.{accs}\n\n"
                "계속할까요?"
            )
        else:
            msg = ("병합 모드입니다.\n\n"
                   + self._merge_preview_text(imported, merged_accounts, created_accounts)
                   + "\n계속할까요?")
        if not confirm(None, "가져오기 확인", msg,
                       ok_label="가져오기", default_ok=True):
            return

        # stocks.json 백업
        if os.path.exists(CONFIG_FILE):
            try:
                shutil.copy2(CONFIG_FILE, BACKUP_FILE)
            except Exception as e:
                print(f"[backup] 오류: {e}")

        # 새 stocks 구성
        if mode == "overwrite":
            # 계좌 구성까지 Excel 것으로 교체. 계좌 정보가 없는 파일이면 기존 계좌를
            # 그대로 두고 _reconcile_accounts 가 전 종목을 첫 계좌에 배정한다.
            if imported_accounts:
                self.accounts = imported_accounts
            new_stocks = normalize_stocks_schema(imported)
        else:
            self.accounts = merged_accounts
            by_key = {self._holding_key(s): s for s in self.stocks}
            new_stocks = []
            for s in imported:
                existing = by_key.get(self._holding_key(s))
                base = dict(existing or {})
                base.update(s)
                if existing and existing.get("uid"):
                    # 병합은 기존 보유분의 평단가/수량 갱신이다. Excel 행마다 새로
                    # 발급된 uid 로 덮으면 같은 보유분이 매번 다른 항목이 돼 행
                    # 위치·계좌 소속이 초기화된다.
                    base["uid"] = existing["uid"]
                new_stocks.append(base)
            imported_keys = {self._holding_key(s) for s in imported}
            for s in self.stocks:
                if self._holding_key(s) not in imported_keys:
                    new_stocks.append(s)
            new_stocks = normalize_stocks_schema(new_stocks)

        self._rebuild(new_stocks)
        self._sync_accounts_to_windows()

        notify(
            None, "가져오기 완료",
            f"총 {len(new_stocks)}개 종목이 적용되었습니다.\n"
            f"이전 데이터는 다음에 백업되었습니다:\n{BACKUP_FILE}"
        )

    # ── 종목 리스트 전체 교체 ─────────────────────────────────────────────
    def _rebuild(self, new_stocks: list[dict]):
        for code in list(self.fetchers):
            self._kill_fetcher(code)
        self.current_prices.clear()

        self.stocks = normalize_stocks_schema(new_stocks)
        self._sync_fx_timer()
        self._save_config()
        self._sync_popover_stocks()
        self._recompute_summary()

        for i, s in enumerate(self.stocks):
            self._spawn_fetcher(s, stagger_idx=i)

    # ── 메모장 ────────────────────────────────────────────────────────────
    def open_memo_dialog(self):
        """투자 메모장 — 모드리스 항상-위 창. 이미 떠 있으면 새로 만들지 않고 앞으로 가져온다."""
        if self._memo_dialog is not None and self._memo_dialog.isVisible():
            self._memo_dialog.raise_()
            self._memo_dialog.activateWindow()
            return
        self._memo_dialog = MemoDialog(
            initial_text=self.memo.get("text", ""),
            initial_geometry=self.memo.get("geometry"),
            opacity=self.popover_opacity,
            on_change=self._on_memo_changed,
        )
        self._memo_dialog.show()
        self._memo_dialog.raise_()
        self._memo_dialog.activateWindow()

    def _on_memo_changed(self, text: str, geometry: list):
        """메모 다이얼로그 콜백 — 텍스트/위치/크기 변경을 저장. 텍스트가 바뀐 경우에만
        수정 시각을 갱신한다(위치·크기 변경은 시각에 영향 없음)."""
        prev = self.memo or {}
        updated_at = prev.get("updated_at")
        if text != prev.get("text", ""):
            updated_at = datetime.now().isoformat(timespec="seconds")
        self.memo = {"text": text, "updated_at": updated_at, "geometry": geometry}
        self._save_config()

    # ── 종목별 메모 ────────────────────────────────────────────────────────
    def _memo_entries(self) -> list:
        """메모가 있는 종목을 최근 수정순으로. 항목: {code,name,text,updated_at,deleted}.

        보유목록에 없는(삭제된) 종목의 메모도 포함하며 deleted=True 로 표시한다.
        이름은 종목이 살아 있으면 현재 종목명, 삭제됐으면 저장소에 남은 마지막 이름."""
        live = {s.get("code"): s for s in self.stocks}
        items = []
        for code, m in self.stock_memos.items():
            text = m.get("text", "")
            if not (text or "").strip():
                continue
            stock = live.get(code)
            name = (stock.get("name") if stock else None) or m.get("name") or code
            items.append({
                "code": code,
                "name": name,
                "text": text,
                "updated_at": m.get("updated_at"),
                "deleted": stock is None,
            })
        items.sort(key=lambda e: e.get("updated_at") or "", reverse=True)
        return items

    def open_stock_memo_list_dialog(self):
        """메모가 있는 보유 종목을 카드 리스트로 모아본다. 카드 클릭 시 해당 종목의
        메모창을 띄운다. 이미 떠 있으면 내용만 갱신하고 앞으로 가져온다."""
        entries = self._memo_entries()
        if self._memo_list_dialog is not None and self._memo_list_dialog.isVisible():
            self._memo_list_dialog.set_entries(entries)
            self._memo_list_dialog.raise_()
            self._memo_list_dialog.activateWindow()
            return
        self._memo_list_dialog = StockMemoListDialog(
            entries=entries,
            opacity=self.popover_opacity,
            on_select=self.open_stock_memo_dialog,
        )
        self._memo_list_dialog.show()
        self._memo_list_dialog.raise_()
        self._memo_list_dialog.activateWindow()

    def open_stock_memo_dialog(self, code: str):
        """종목별 메모 — 모드리스 항상-위 창을 종목마다 띄운다. 코드로 저장소를 조회하므로
        삭제된 종목의 메모도 열 수 있다(제목이 빨간 '종목명 (미보유)'). 이미 떠 있으면 앞으로 가져온다."""
        if not code:
            return
        existing = self._stock_memo_dialogs.get(code)
        if existing is not None and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return
        memo = normalize_memo(self.stock_memos.get(code))
        stock = next((s for s in self.stocks if s.get("code") == code), None)
        name = (stock.get("name") if stock else None) or (self.stock_memos.get(code) or {}).get("name") or code
        deleted = stock is None
        dlg = MemoDialog(
            initial_text=memo.get("text", ""),
            initial_geometry=memo.get("geometry"),
            opacity=self.popover_opacity,
            on_change=lambda text, geom, c=code: self._on_stock_memo_changed(c, text, geom),
            title=f"📝 {name} (미보유)" if deleted else f"📝 {name}",
            deleted=deleted,
        )
        self._stock_memo_dialogs[code] = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_stock_memo_changed(self, code: str, text: str, geometry: list):
        """종목별 메모 콜백 — 코드별 저장소(stock_memos)를 갱신·저장한다.

        텍스트가 비면 항목을 통째로 지운다(메모창을 비우면 사라지는 동작). 저장소는
        종목 삭제와 무관하므로, 같은 코드 종목을 다시 추가하면 메모가 자동으로 다시 붙는다."""
        prev = normalize_memo(self.stock_memos.get(code))
        updated_at = prev.get("updated_at")
        if text != prev.get("text", ""):
            updated_at = datetime.now().isoformat(timespec="seconds")
        if (text or "").strip():
            stock = next((s for s in self.stocks if s.get("code") == code), None)
            name = (stock.get("name") if stock else None) or (self.stock_memos.get(code) or {}).get("name") or code
            self.stock_memos[code] = {
                "text": text, "updated_at": updated_at, "geometry": geometry, "name": name,
            }
        else:
            self.stock_memos.pop(code, None)
        self._save_config()
        self._refresh_memo_list_if_open()

    def _refresh_memo_list_if_open(self):
        """종목별 메모 모아보기 창이 떠 있으면 최신 목록으로 자동 갱신한다."""
        if self._memo_list_dialog is not None and self._memo_list_dialog.isVisible():
            self._memo_list_dialog.set_entries(self._memo_entries())

    # ── 도움말 ────────────────────────────────────────────────────────────
    def open_help_dialog(self):
        # 예전 'Pinstock 정보' 메뉴를 도움말로 흡수했다 — 업데이트 확인 콜백을
        # 넘겨 도움말 'Pinstock 정보' 섹션의 '🔄 업데이트 확인' 링크를 살린다.
        HelpDialog(on_check_update=self.open_update_dialog).exec()

    # ── 재시작 ────────────────────────────────────────────────────────────
    def restart_app(self):
        """같은 실행 명령으로 새로 띄우고 지금 프로세스는 종료한다.

        새 프로세스는 이 프로세스가 aboutToQuit 저장(_save_config)까지 마치고
        끝나기를 기다렸다가 뜬다 — core/restart.py. 새 프로세스를 못 띄웠으면
        종료하지 않는다: 그대로 끄면 사용자에겐 앱이 그냥 꺼진 것으로 보인다.
        Windows WidgetManager.restart_app 과 쌍.
        """
        try:
            launch_relaunch()
        except Exception as e:
            print(f"[restart] 새 프로세스 실행 실패: {e}")
            notify(None, "재시작", "Pinstock 을 다시 시작하지 못했습니다.",
                   informative=str(e))
            return
        self.app.quit()

    # ── 업데이트 확인 ─────────────────────────────────────────────────────
    # Windows WidgetManager 와 1:1 대응되는 패턴 — 다이얼로그가 결과를 manager 에
    # 반영하도록 콜백을 넘겨주고, 하루 1회 체크/건너뛴 버전은 manager 가 책임진다.
    def open_update_dialog(self):
        dlg = UpdateDialog(
            on_release_seen=self._on_release_seen,
            on_skip_version=self._on_skip_version,
        )
        dlg.exec()

    def _open_update_prompt(self, release: updater.ReleaseInfo):
        """자동 체크가 새 버전을 찾았을 때 곧장 띄우는 모달 — 이미 받아둔 릴리즈를
        넘겨 API 재호출을 막는다."""
        UpdateDialog(
            on_release_seen=self._on_release_seen,
            on_skip_version=self._on_skip_version,
            prefetched_release=release,
        ).exec()

    def _on_release_seen(self, release: updater.ReleaseInfo):
        """UpdateDialog 가 API 조회에 성공했을 때 호출 — 오늘 체크한 것으로 기록."""
        self.update_last_check_date = date.today()
        self._save_config()

    def _on_skip_version(self, version: str):
        """'이 버전에서는 업데이트를 하지 않음' — 해당 버전은 자동 체크에서 다시 묻지 않음."""
        self.update_skipped_version = version
        self._save_config()

    def _maybe_run_auto_update_check(self):
        """시작 시 1회 진입점. 오늘 이미 확인했으면(껐다 켜도) 건너뛴다."""
        if not updater.can_self_update():
            return
        if self.update_last_check_date == date.today():
            return

        def worker():
            rel = updater.fetch_latest_release()
            self._update_signals.done.emit(rel)
        threading.Thread(target=worker, daemon=True).start()

    def _on_auto_check_done(self, release):
        """백그라운드 fetch 완료 — 메인 스레드에서 호출됨."""
        if release is None:
            # 실패는 silent. 날짜 기록 안 함 → 다음 실행 때 재시도.
            return
        # 조회에 성공했으니 오늘 체크한 것으로 기록 (껐다 켜도 오늘은 재확인 안 함).
        self.update_last_check_date = date.today()
        self._save_config()
        if (
            updater.is_newer(__version__, release.version)
            and release.version != self.update_skipped_version
        ):
            self._open_update_prompt(release)

    def _check_update_completed(self):
        """직전 실행에서 적용한 업데이트가 실제로 반영됐으면 완료 안내를 한 번 띄운다."""
        pending = updater.read_and_clear_pending_update()
        if pending and pending == __version__:
            notify(
                None,
                "업데이트 완료",
                f"버전 v{pending} 으로 업데이트되었습니다.",
            )

    def _check_previous_update_error(self):
        """이전 실행에서 헬퍼가 남긴 에러 로그가 있으면 사용자에게 한 번 보여주고 삭제."""
        log = updater.read_and_clear_last_error()
        if not log:
            return
        notify(
            None,
            "이전 업데이트 실패",
            updater.humanize_error(log) + "\n\n오류 원문:\n" + log,
        )
