"""Windows 환경 위젯 오케스트레이션."""

import os
import sys
import copy
import shutil
import threading
from pathlib import Path
from datetime import datetime, date

from PyQt6.QtWidgets import (
    QApplication, QMenu, QSystemTrayIcon, QFileDialog,
)
from PyQt6.QtCore import Qt, QEvent, QTimer, QObject, pyqtSignal
from PyQt6.QtGui import (
    QIcon, QAction, QPixmap, QPainter, QFont, QColor, QBrush, QPen,
)


# ─── 자동 업데이트 체크 설정 ──────────────────────────────────────────────
# 하루 1회 — 오늘 이미 확인했으면(last_check_date == 오늘) 껐다 켜도 다시 확인하지 않는다.
_AUTO_CHECK_STARTUP_DELAY_MS = 5 * 1000        # 앱 시작 후 5초 뒤 (차트 다 뜬 뒤)
_PREV_ERROR_CHECK_DELAY_MS = 1500              # 시작 직후 1.5초


class _SelectionEventFilter(QObject):
    """'위젯 묶어 옮기기' 의 묶음 해제 조건을 앱 전역에서 한 곳으로 모아 처리한다.

    위젯이 각자 top-level 창이고 라벨·차트 같은 자식이 많아, 위젯별 시그널로는
    '묶음 밖을 눌렀다' 와 Esc 를 흘리는 경로가 생긴다. QApplication 에 걸어 두면
    어느 창의 어느 자식으로 가는 이벤트든 여기를 먼저 지난다.
    """

    def __init__(self, manager):
        super().__init__()
        self._manager = manager

    def eventFilter(self, obj, event):
        m = self._manager
        if not m._selected_uids:
            return False
        etype = event.type()
        if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            m.clear_widget_selection()
            return True
        if (etype == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
                and hasattr(event, "globalPosition")):
            # 어느 객체가 받았는지로 판단하면 안 된다. 같은 누름이 위젯·자식·네이티브
            # 창으로 여러 번 전달되는데, 창 객체 차례에는 소속 위젯을 찾지 못해
            # 묶인 위젯을 끌려고 누른 순간 묶음이 풀렸다. 좌표로 보면 어느 객체가
            # 받았든 답이 같다.
            if not m._point_on_selected(event.globalPosition().toPoint()):
                m.clear_widget_selection()
        return False


class _UpdateCheckSignals(QObject):
    """백그라운드 fetch 결과를 메인 스레드로 안전하게 옮기는 통로."""
    done = pyqtSignal(object)   # ReleaseInfo or None


def _resolve_app_icon() -> QIcon:
    # PyInstaller 번들이면 sys._MEIPASS/assets, 개발 모드면 레포 루트/assets
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass) / "assets"
    else:
        base = Path(__file__).resolve().parent.parent.parent / "assets"
    ico = base / "Pinstock.ico"
    if ico.exists():
        return QIcon(str(ico))
    return QIcon()

from ..__version__ import __version__
from ..core import updater, stock_index
from ..core.autostart import autostart_supported, is_autostart_enabled, set_autostart
from ..core.restart import launch_relaunch
from ..core.api import fetch_usd_krw_rate
from ..core.portfolio import (
    is_us_stock, portfolio_totals, display_name, get_us_name_mode, set_us_name_mode,
)
from ..core.reveal import reveal_in_file_manager
from ..core.storage import (
    CONFIG_FILE, BACKUP_FILE,
    ACCOUNT_FILTER_ALL, ensure_accounts, normalize_account_filter,
    merge_account_duplicates, stock_in_account, reconcile_imported_accounts,
    ConfigLoadError, read_config, write_config_atomic, rotate_daily_backup,
    export_stocks_to_excel, import_stocks_from_excel, normalize_stocks_schema,
    normalize_stock_schema,
    normalize_watchlist_schema, normalize_tags, prune_watch_tags, normalize_memo,
    normalize_stock_memos,
)
from .theme import C, TRAY_MENU_STYLE
from .floating_widget import StockWidget, TagGroupWidget
from .chart_widget import PinController
from .master_widget import MasterWidget
from .selection_overlay import RegionSelectOverlay
from .manage_dialog import (
    AccountManagerDialog,
    BuyPreviewDialog, StockDialog, ManageStocksDialog, ManageWatchlistDialog, ImportModeDialog,
    fetch_quote_for_stock,
)
from ..ui_common.update_dialog import UpdateDialog
from ..ui_common.help_dialog import HelpDialog
from ..ui_common.confirm import confirm, confirm_delete, notify
from ..ui_common.memo_dialog import MemoDialog
from ..ui_common.stock_memo_list_dialog import StockMemoListDialog


# 태그 미지정 관심종목을 묶는 그룹의 키/제목/색
_UNTAGGED_KEY = "__untagged__"
_UNTAGGED_TITLE = "태그 없음"


# ─── 전체 위젯 관리자 ─────────────────────────────────────────────────────────
class WidgetManager:
    def __init__(self, app: QApplication):
        self.app = app
        self.stocks: list[dict] = []
        # 계좌 레지스트리 [{id,name,color}] 와 현재 보고 있는 계좌("ALL" 또는 계좌 id).
        # 불변식(최소 1개·소속 유효·uid 유일)은 _reconcile_accounts() 가 세운다.
        self.accounts: list[dict] = []
        self.account_filter: str = ACCOUNT_FILTER_ALL
        self.watchlist: list[dict] = []   # 관심종목 — 보유와 독립된 별도 목록
        self.watch_tags: list[dict] = []  # 관심종목 태그 레지스트리 {id,name,color}
        # 확대 일봉 팝업 표시 설정(이동평균선 + 배경 종목명 + 표시 기간) — 모든 관심 행이 공유(제자리 갱신).
        # popup_months 만 정수(1~6개월), 나머지는 on/off 불리언이다.
        self.watch_ma: dict = {"ma5": True, "ma20": True, "ma60": True,
                               "show_name": True, "popup_months": 3,
                               "axis_date": False, "axis_price": False,
                               "show_volume": False, "candle_unit": "day"}
        # 확대 팝업 고정/hover 조율자 — 모든 관심 그룹·행이 공유 (팝업 한 번에 1개만)
        self.watch_pin_controller = PinController()
        # 키는 code 가 아니라 보유 항목의 uid 다 — 계좌가 다르면 같은 종목을 각자
        # 보유할 수 있어 code 를 키로 쓰면 위젯 하나가 다른 하나를 덮어쓴다.
        self.widgets: dict[str, StockWidget] = {}
        # 관심종목은 태그별 그룹 위젯으로 표시 (key: tag_id 또는 "__untagged__")
        self.watch_groups: dict[str, TagGroupWidget] = {}
        # 그룹별 위치/고정 상태 {key: {"pos":[x,y], "pinned":bool}}
        self.watch_group_state: dict[str, dict] = {}
        # '위젯 묶어 옮기기' 로 묶인 위젯들. 한 번 옮겨도 유지돼 여러 번 미세조정할
        # 수 있고, Esc · 묶음 밖 위젯 클릭 · 메뉴 재실행 · 우클릭 해제로 풀린다.
        self._selected_uids: set[str] = set()
        self._select_overlay: RegionSelectOverlay | None = None
        self._selection_filter = _SelectionEventFilter(self)
        app.installEventFilter(self._selection_filter)
        self.uniform_w: int = StockWidget.MIN_W
        self.uniform_watch_w: int = TagGroupWidget.WIDTH   # 관심 그룹 고정 너비 (보유와 별개)
        self.is_hidden: bool = False    # 위젯 전체 숨김 상태
        self.watch_visible: bool = True  # 관심종목 위젯 표시 여부 (메뉴 켜기/끄기)
        # 마스터 위젯 (포트폴리오 요약)
        self.master_widget: MasterWidget | None = None
        # 마스터 위젯의 데이터를 표시할지 여부. False 면 위젯은 그대로 화면에 있지만
        # 4지표/종목 손익이 ••••• 로 마스킹된다 (macOS '자산 정보 숨기기' 와 동등).
        # stocks.json 의 master.visible 키와 1:1 매핑 — 기존 사용자 설정 호환을 위해
        # 의미만 재정의하고 키/변수명은 유지한다.
        self.master_visible: bool = True
        self.master_pos: list | None = None   # None → 기본 위치
        # macOS 팝오버에서 쓰는 자산 정보 숨김 / 팝오버 투명도 — Windows 에서는
        # UI 노출은 없고 round-trip 보존만 한다 (한쪽에서 저장하면 다른쪽에서도 유지되도록).
        self.assets_hidden: bool = False
        self.popover_opacity: float = 1.0
        self.usd_krw_rate: float | None = None
        self.us_return_basis: str = "krw"   # 미국 주식 수익률 표시 기준 (krw|usd)
        self.market_filter: str = "ALL"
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

        # 투명도 슬라이더가 멈춘 뒤에만 click-through 토글 + 설정 저장 — 50% 경계를
        # 지날 때 setWindowFlag 로 윈도우가 재생성되며 발생하던 멈칫을 없앤다.
        self._opacity_settle_timer = QTimer()
        self._opacity_settle_timer.setSingleShot(True)
        self._opacity_settle_timer.timeout.connect(self._on_opacity_settle)

        self.fx_timer = QTimer()
        self.fx_timer.timeout.connect(self._fetch_usd_krw_rate)
        self._layout_reflow_pending: bool = False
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
        # 로드 직후 계좌 불변식을 한 번 세운다 — 위젯 생성이 uid 를 키로 쓰므로
        # 이 시점에 모든 보유분이 uid 와 소속 계좌를 갖고 있어야 한다.
        self._reconcile_accounts()
        self._setup_tray()
        self._spawn_all()
        self._sync_watch_groups()
        self._sync_fx_timer()

        # 시작 직후 — 설정 로드 문제 안내 (있을 때만)
        QTimer.singleShot(_PREV_ERROR_CHECK_DELAY_MS, self._show_config_warning)
        # 시작 직후 — 이전 업데이트 실패 로그 / 직전 업데이트 완료 여부 안내
        QTimer.singleShot(_PREV_ERROR_CHECK_DELAY_MS, self._check_previous_update_error)
        QTimer.singleShot(_PREV_ERROR_CHECK_DELAY_MS, self._check_update_completed)
        # 시작 5초 뒤 — 자동 업데이트 체크 (오늘 체크 여부/can_self_update 검사 후 실제 호출)
        QTimer.singleShot(_AUTO_CHECK_STARTUP_DELAY_MS, self._maybe_run_auto_update_check)

        # 종목 검색 중간(substring) 보강용 로컬 인덱스 — 백그라운드 1회 수집
        stock_index.start_background_refresh()

    # ── 전체 위젯 표시/숨김 토글 ─────────────────────────────────────────
    def toggle_visibility(self):
        self.is_hidden = not self.is_hidden
        # 표시 복귀 시 종목별 hidden 상태와 시장 필터를 함께 보존
        stock_by_uid = {s["uid"]: s for s in self.stocks}
        for uid, w in self.widgets.items():
            if self.is_hidden:
                w.hide()
            elif self._is_stock_visible(stock_by_uid.get(uid, {})):
                w.show()
            else:
                w.hide()
        # 관심 그룹 위젯도 전체 토글에 함께 따름 (관심종목 켜기/끄기 상태도 함께 존중)
        for w in self.watch_groups.values():
            if self.is_hidden or not self.watch_visible:
                w.hide()
            else:
                w.show()
        # 마스터 위젯도 전체 토글에 함께 따름. master_visible 은 위젯 표시 여부가
        # 아니라 데이터 마스킹 여부라 여기서는 신경 쓰지 않는다 (마스킹 상태는 별개).
        if self.master_widget:
            if self.is_hidden:
                self.master_widget.hide()
            else:
                self.master_widget.show()
        self.toggle_act.setText("👀   표시하기" if self.is_hidden else "🙈   숨기기")

    # ── 관심종목 위젯만 켜기/끄기 ────────────────────────────────────────────
    def _watch_toggle_text(self) -> str:
        return "⭐   관심종목 끄기" if self.watch_visible else "⭐   관심종목 켜기"

    def toggle_watch_visible(self):
        """관심종목 위젯 전체를 켜고/끈다 (보유 위젯·전체 숨김과 별개)."""
        self.watch_visible = not self.watch_visible
        for w in self.watch_groups.values():
            if self.watch_visible and not self.is_hidden:
                w.show()
            else:
                w.hide()
        self.watch_toggle_act.setText(self._watch_toggle_text())
        self._save_config()

    # ── 미국 주식 수익률 표시 기준 (원화 / 달러) ──────────────────────────────
    def _us_basis_text(self) -> str:
        label = "달러" if self.us_return_basis == "usd" else "원화"
        return f"💱   미국 수익률 기준: {label}"

    def toggle_us_return_basis(self):
        """미국 주식 상세의 수익률(%)을 원화 기준(환율 포함) ↔ 달러 기준(주가만) 전환."""
        self.us_return_basis = "usd" if self.us_return_basis == "krw" else "krw"
        self.us_basis_act.setText(self._us_basis_text())
        for w in self.widgets.values():
            w.set_us_return_basis(self.us_return_basis)
        self._save_config()

    # ── 미국 종목 이름 표시 방식 (풀네임 / 티커) ─────────────────────────────
    def _us_name_text(self) -> str:
        label = "티커" if get_us_name_mode() == "ticker" else "이름"
        return f"🔤   미국 종목 표시: {label}"

    def toggle_us_name_mode(self):
        """미국 종목 이름을 풀네임 ↔ 티커로 전환. 보유 위젯·관심 행·마스터 목록에 바로 반영."""
        set_us_name_mode("name" if get_us_name_mode() == "ticker" else "ticker")
        self.us_name_act.setText(self._us_name_text())
        for w in self.widgets.values():
            w.refresh_name()
        for g in self.watch_groups.values():
            g.refresh_names()
        # 이름 길이가 바뀌므로 통일 너비를 다시 맞추고(티커면 좁아짐) 마스터 목록도 다시 그린다
        self._apply_uniform_width()
        self._recompute_master()
        self._save_config()

    # ── 위치 초기화 ───────────────────────────────────────────────────────
    def reset_positions(self):
        """각 위젯을 현재 위치한 모니터의 우상단부터 column-wrap 방식으로 정렬.
        - 첫 column이 화면 세로 영역을 넘어가면 그 왼쪽에 새 column을 시작
        - 마스터 위젯이 표시 중이면 자기 모니터의 우상단 첫 자리에 두고,
          모든 column은 마스터 아래 y부터 시작 (마스터보다 위로는 가지 않음)"""
        # 자동 배치가 돌고 나면 아까 묶어 둔 구성이 더는 의미가 없다
        self.clear_widget_selection()
        MARGIN_X      = 20   # 화면 우측 여백
        MARGIN_Y      = 60   # 화면 상단 여백
        MARGIN_BOTTOM = 20   # 화면 하단 여백 (이 안쪽으로만 위젯 배치)
        GAP           = 4    # 같은 column 내 위젯 간 세로 간격
        COL_GAP       = 8    # column 사이 가로 간격

        # 마스터 위젯이 표시 중인 모니터 파악
        master_screen = None
        master_offset = 0
        if self.master_widget and self.master_widget.isVisible():
            mc = self.master_widget.frameGeometry().center()
            master_screen = QApplication.screenAt(mc) or QApplication.primaryScreen()
            mgeo = master_screen.availableGeometry()
            mx = mgeo.x() + mgeo.width() - self.master_widget.width() - MARGIN_X
            my = mgeo.y() + MARGIN_Y
            self.master_widget.move(mx, my)
            self.master_pos = [mx, my]
            master_offset = self.master_widget.height() + GAP

        # 위젯을 현재 속한 모니터별로 그룹화 (stocks 순서 보존).
        # 숨김(hidden=True) 종목은 자리를 차지하지 않도록 제외 — 빈 슬롯 방지.
        groups: dict = {}
        for s in self.stocks:
            if not self._is_stock_visible(s):
                continue
            w = self.widgets.get(s["uid"])
            if not w:
                continue
            center = w.frameGeometry().center()
            screen = QApplication.screenAt(center) or QApplication.primaryScreen()
            groups.setdefault(screen, []).append((s, w))

        widget_w = self.uniform_w

        for screen, items in groups.items():
            geo = screen.availableGeometry()
            col_top_y = geo.y() + MARGIN_Y + (master_offset if screen is master_screen else 0)
            first_col_x = geo.x() + geo.width() - widget_w - MARGIN_X
            bottom_y = geo.y() + geo.height() - MARGIN_BOTTOM
            self._place_widgets_in_columns(
                items, first_col_x, col_top_y, bottom_y, GAP, COL_GAP
            )

        self._save_config()
        # 숨김 상태라면 자동으로 다시 표시
        if self.is_hidden:
            self.toggle_visibility()

    # ── 관심 그룹 위젯 위치 초기화 (좌상단) ─────────────────────────────────
    def reset_watch_positions(self):
        """관심 그룹 위젯을 현재 모니터의 좌상단부터 column-wrap(오른쪽으로 확장)
        정렬. 펼침 높이가 아니라 헤더(접힘) 높이를 기준으로 타일링한다."""
        MARGIN_X      = 20
        MARGIN_Y      = 60
        MARGIN_BOTTOM = 20
        GAP           = 6
        COL_GAP       = 8

        # 그룹 위젯을 현재 속한 모니터별로 그룹화 (생성 순서 보존)
        by_screen: dict = {}
        for key, w in self.watch_groups.items():
            center = w.frameGeometry().center()
            screen = QApplication.screenAt(center) or QApplication.primaryScreen()
            by_screen.setdefault(screen, []).append((key, w))

        slot_h = TagGroupWidget.HEADER_H
        for screen, groups in by_screen.items():
            geo = screen.availableGeometry()
            x = geo.x() + MARGIN_X
            y = geo.y() + MARGIN_Y
            bottom_y = geo.y() + geo.height() - MARGIN_BOTTOM
            for key, w in groups:
                if y > geo.y() + MARGIN_Y and y + slot_h > bottom_y:
                    x += w.width() + COL_GAP
                    y = geo.y() + MARGIN_Y
                w.move(x, y)
                self.watch_group_state.setdefault(key, {})["pos"] = [x, y]
                y += slot_h + GAP

        self._save_config()
        # 숨김 상태라면 자동으로 다시 표시
        if self.is_hidden:
            self.toggle_visibility()

    # ── 마스터 화면에 모든 위젯 모으기 ─────────────────────────────────────
    def gather_to_master_screen(self):
        """모든 위젯을 마스터 위젯이 있는 화면으로 끌어모아 column-wrap 정렬.
        멀티 모니터에 분산된 위젯을 한 화면에 모을 때 사용.
        - 마스터 표시 중: 그 모니터 우상단에 마스터를 두고 아래로 column-wrap
        - 마스터 없음/숨김: 주 모니터 우상단부터 column-wrap (fallback)"""
        MARGIN_X      = 20
        MARGIN_Y      = 60
        MARGIN_BOTTOM = 20
        GAP           = 4
        COL_GAP       = 8

        # 대상 화면 결정: 마스터 표시 중이면 그 모니터, 아니면 주 모니터
        master_active = bool(self.master_widget and self.master_widget.isVisible())
        if master_active:
            mc = self.master_widget.frameGeometry().center()
            target_screen = QApplication.screenAt(mc) or QApplication.primaryScreen()
        else:
            target_screen = QApplication.primaryScreen()

        geo = target_screen.availableGeometry()
        widget_w = self.uniform_w

        # 마스터 위젯을 대상 화면 우상단 첫자리에 (표시 중일 때만)
        master_offset = 0
        if master_active:
            mx = geo.x() + geo.width() - self.master_widget.width() - MARGIN_X
            my = geo.y() + MARGIN_Y
            self.master_widget.move(mx, my)
            self.master_pos = [mx, my]
            master_offset = self.master_widget.height() + GAP

        # 표시 종목만 stocks 순서대로 column-wrap 정렬 (숨김은 빈 슬롯 방지를 위해 제외)
        visible_items = [
            (s, self.widgets[s["uid"]])
            for s in self.stocks
            if not s.get("hidden", False) and s["uid"] in self.widgets
        ]
        col_top_y = geo.y() + MARGIN_Y + master_offset
        bottom_y = geo.y() + geo.height() - MARGIN_BOTTOM
        first_col_x = geo.x() + geo.width() - widget_w - MARGIN_X

        self._place_widgets_in_columns(
            visible_items, first_col_x, col_top_y, bottom_y, GAP, COL_GAP
        )

        self._save_config()
        # 숨김 상태라면 자동으로 다시 표시
        if self.is_hidden:
            self.toggle_visibility()

    # ── 위젯 묶어 옮기기 ──────────────────────────────────────────────────
    def start_group_move(self):
        """영역을 드래그해 위젯을 묶는다. 묶인 위젯 하나를 끌면 함께 움직인다."""
        if self.is_hidden:
            notify(
                None, "위젯 묶어 옮기기",
                "위젯이 숨겨져 있습니다.\n먼저 위젯을 표시한 뒤 다시 시도해주세요.")
            return
        if self._is_click_through_opacity(self.popover_opacity):
            # 이 투명도에서는 위젯이 클릭 통과 모드라 애초에 끌 수가 없다. 묶기만
            # 되면 강조 표시만 남고 옮기지 못해 갇힌 것처럼 보인다.
            notify(
                None, "위젯 묶어 옮기기",
                f"투명도가 {int(self.CLICK_THROUGH_OPACITY * 100)}% 이하일 때는"
                " 위젯이 클릭을 통과시켜 옮길 수 없습니다.\n"
                "마스터 위젯의 투명도 슬라이더를 올린 뒤 다시 시도해주세요.")
            return
        if not any(w.isVisible() for w in self.widgets.values()):
            notify(
                None, "위젯 묶어 옮기기", "화면에 표시된 위젯이 없습니다.")
            return

        self.clear_widget_selection()
        overlay = RegionSelectOverlay()
        overlay.region_selected.connect(self._on_region_selected)
        overlay.cancelled.connect(self._on_region_cancelled)
        self._select_overlay = overlay
        overlay.show()

    def _on_region_cancelled(self):
        self._select_overlay = None

    def _on_region_selected(self, rect):
        self._select_overlay = None
        # 영역에 걸치기만 해도 잡는다 — 완전히 감싸도록 요구하면 긴 위젯을 고르기가
        # 번거롭고, 사용자가 기대하는 고무줄 선택 동작과도 다르다.
        uids = [uid for uid, w in self.widgets.items()
                if w.isVisible() and rect.intersects(w.frameGeometry())]
        if not uids:
            notify(
                None, "위젯 묶어 옮기기", "선택한 영역에 위젯이 없습니다.")
            return
        self._selected_uids = set(uids)
        for uid in uids:
            self.widgets[uid].set_selected(True)
        # Esc 는 앱 창 하나가 활성일 때만 들어온다. 방금 묶은 위젯에 포커스를 줘
        # 선택 직후에도 Esc 가 바로 먹히게 한다.
        first = self.widgets[uids[0]]
        first.activateWindow()
        first.setFocus(Qt.FocusReason.OtherFocusReason)

    def dispose(self):
        """앱에 걸어 둔 이벤트 필터를 떼어낸다.

        실사용에서는 매니저가 앱과 수명이 같아 부를 일이 없다. 다만 떼지 않은 채
        필터 객체가 파괴되면 앱에는 설치된 채로 남아 다음 이벤트에서 죽은 객체를
        부른다 — 한 프로세스에서 매니저를 여러 번 만드는 테스트에서 실제로 그렇게
        간헐적 크래시가 났다.
        """
        self.clear_widget_selection()
        if self._selection_filter is not None:
            self.app.removeEventFilter(self._selection_filter)
            self._selection_filter = None

    def _point_on_selected(self, global_pos) -> bool:
        """전역 좌표가 묶인 위젯 위인지. 묶음을 유지할지 풀지의 기준이다."""
        for uid in self._selected_uids:
            w = self.widgets.get(uid)
            if w is not None and w.isVisible() and w.frameGeometry().contains(global_pos):
                return True
        return False

    def clear_widget_selection(self):
        for uid in self._selected_uids:
            w = self.widgets.get(uid)
            if w is not None:
                w.set_selected(False)
        self._selected_uids.clear()

    def _on_widget_dragged(self, uid: str, delta):
        if uid not in self._selected_uids:
            return
        for other in self._selected_uids:
            if other == uid:
                continue
            w = self.widgets.get(other)
            if w is not None:
                w.move(w.pos() + delta)

    def _on_widget_drag_finished(self, uid: str):
        if uid not in self._selected_uids:
            return
        # 여러 개를 한꺼번에 옮긴 뒤라 위치를 바로 저장한다
        self.save_positions()

    # ── 통일 너비 계산/적용 ───────────────────────────────────────────────
    def _calc_uniform_width(self) -> int:
        """모든 종목명 중 가장 긴 이름 기준 통일 너비."""
        w = StockWidget.MIN_W
        for s in self.stocks:
            w = max(w, StockWidget.calc_width_for_name(display_name(s)))
        return w

    def _apply_uniform_width(self):
        """현재 너비를 재계산해 모든 위젯에 적용."""
        new_w = self._calc_uniform_width()
        if new_w == self.uniform_w:
            return
        self.uniform_w = new_w
        for w in self.widgets.values():
            w.set_width(new_w)
        if self.master_widget:
            self.master_widget.set_uniform_width(new_w)

    def _matches_market_filter(self, stock: dict) -> bool:
        if self.market_filter == "ALL":
            return True
        market = "US" if is_us_stock(stock) else "KR"
        return market == self.market_filter

    def _is_stock_visible(self, stock: dict) -> bool:
        if not stock:
            return False
        # 계좌와 시장은 서로 독립된 축이라 AND 로 묶는다.
        return (not stock.get("hidden", False)
                and self._matches_market_filter(stock)
                and stock_in_account(stock, self.account_filter))

    # ── 관심 그룹 고정 너비 / 표시 여부 ───────────────────────────────────
    def _calc_uniform_watch_width(self) -> int:
        """고정 너비. 가장 긴 이름에 맞춰 늘리지 않는다 — 폭을 넘는 이름은 그룹
        행에서 …로 줄이고 hover 시 전체를 보여준다."""
        return TagGroupWidget.WIDTH

    def _is_watch_visible(self, item: dict) -> bool:
        # 관심도 보유와 동일하게 시장 필터를 적용 (macOS 팝오버 관심 뷰와 일관)
        if not item:
            return False
        return not item.get("hidden", False) and self._matches_market_filter(item)

    def _default_watch_group_pos(self, idx: int) -> tuple[int, int]:
        """저장된 pos 가 없을 때의 기본 그룹 위치 — 주 모니터 좌상단 아래로 stack."""
        geo = QApplication.primaryScreen().availableGeometry()
        x = geo.x() + 20
        y = geo.y() + 60 + idx * (TagGroupWidget.HEADER_H + 10)
        return x, y

    @staticmethod
    def _place_widgets_in_columns(
        items: list[tuple[dict, StockWidget]],
        first_col_x: int,
        col_top_y: int,
        bottom_y: int,
        gap: int,
        col_gap: int,
        direction: int = -1,
    ):
        """column-wrap 배치. direction=-1 이면 새 column 이 왼쪽으로(보유, 우상단 시작),
        +1 이면 오른쪽으로(관심, 좌상단 시작) 진행한다."""
        x = first_col_x
        y = col_top_y
        for s, w in items:
            h = w.height() or StockWidget.COMPACT_H
            if y > col_top_y and y + h > bottom_y:
                x += direction * (w.width() + col_gap)
                y = col_top_y
            w.move(x, y)
            s["pos"] = [x, y]
            y += h + gap

    def _on_market_filter_changed(self, market: str):
        self.market_filter = market if market in {"ALL", "KR", "US"} else "ALL"
        self._apply_filters()
        self._recompute_master()

    def _on_account_filter_changed(self, account_id: str):
        """보고 있는 계좌 변경. 요약은 화면에 보이는 것의 합이므로 같이 다시 센다."""
        self.account_filter = normalize_account_filter(account_id, self.accounts)
        self._apply_filters()
        self._recompute_master()
        self._save_config()

    def _account_bar_color(self, stock: dict) -> str:
        """위젯 좌측에 표시할 계좌색. 표시할 이유가 없으면 빈 문자열.

        '전체' 보기에서 계좌가 2개 이상일 때만 쓴다 — 특정 계좌를 보는 중이면 전
        위젯이 같은 계좌라 색이 아무 정보도 주지 않는다.
        """
        if len(self.accounts) < 2 or self.account_filter != ACCOUNT_FILTER_ALL:
            return ""
        aid = stock.get("account_id")
        return next((a.get("color", "") for a in self.accounts if a.get("id") == aid), "")

    def _sync_account_bars(self):
        for s in self.stocks:
            w = self.widgets.get(s["uid"])
            if w:
                w.set_account_color(self._account_bar_color(s))

    def _apply_visibility(self):
        """각 위젯의 표시 여부만 현재 필터에 맞춘다 — 위치는 건드리지 않는다.

        계좌 이동처럼 '한 종목의 소속만 바뀐' 경우에 쓴다. 여기서 재정렬까지 하면
        평단가만 고친 사용자의 위젯 배치가 통째로 흐트러진다."""
        for s in self.stocks:
            w = self.widgets.get(s["uid"])
            if not w:
                continue
            if self.is_hidden or not self._is_stock_visible(s):
                w.hide()
            else:
                w.show()
        self._sync_account_bars()

    def _apply_filters(self):
        """계좌·시장 필터를 위젯 표시와 배치에 반영한다 (필터를 바꿨을 때)."""
        # 숨겨진 위젯이 묶인 채로 남으면 보이지 않는 것이 따라 움직인다
        self.clear_widget_selection()
        self._apply_visibility()
        # 관심 그룹도 같은 시장 필터를 적용 — 멤버 구성이 바뀌므로 그룹을 다시 구성
        # (관심종목은 계좌를 타지 않는다 — 전 계좌가 하나의 목록을 공유한다)
        self._sync_watch_groups()
        self._compact_visible_widgets()
        if self.master_widget:
            self.master_widget.set_market_filter(self.market_filter)
            self.master_widget.set_account_filter(self.account_filter)
            self.master_widget.sync_aux_windows()

    # ── 트레이 ─────────────────────────────────────────────────────────────
    def _setup_tray(self):
        icon = self._make_tray_icon()
        self.tray = QSystemTrayIcon(icon)
        self.tray.setToolTip("Pinstock")

        menu = QMenu()
        menu.setStyleSheet(TRAY_MENU_STYLE)

        add_act    = QAction("➕   종목 추가",   menu)
        manage_act = QAction("📋   종목 관리",   menu)
        account_act = QAction("🏦   계좌 관리",  menu)
        watch_add_act    = QAction("⭐   관심종목 추가", menu)
        watch_manage_act = QAction("⭐   관심종목 관리", menu)
        self.watch_toggle_act = QAction(self._watch_toggle_text(), menu)
        export_act = QAction("📤   Excel로 내보내기", menu)
        import_act = QAction("📥   Excel에서 가져오기", menu)
        self.toggle_act = QAction("🙈   숨기기", menu)
        self.master_toggle_act = QAction(self._master_toggle_text(), menu)
        self.us_basis_act = QAction(self._us_basis_text(), menu)
        self.us_name_act = QAction(self._us_name_text(), menu)
        reset_act  = QAction("📐   위치 초기화", menu)
        watch_reset_act = QAction("📐   관심 위치 초기화", menu)
        gather_act = QAction("🎯   마스터 화면에 정렬", menu)
        group_move_act = QAction("🔲   위젯 묶어 옮기기", menu)
        self.autostart_act = QAction("🚀   시작 시 자동 실행", menu)
        self.autostart_act.setCheckable(True)
        memo_act   = QAction("📝   메모장",      menu)
        memo_list_act = QAction("🗒️   종목별 메모", menu)
        help_act   = QAction("❓   도움말",      menu)
        restart_act = QAction("🔄   재시작",     menu)
        quit_act   = QAction("❌   종료",        menu)
        add_act.triggered.connect(self.open_add_dialog)
        manage_act.triggered.connect(self.open_manage_dialog)
        account_act.triggered.connect(self.open_account_dialog)
        watch_add_act.triggered.connect(self.open_add_watch_dialog)
        watch_manage_act.triggered.connect(self.open_manage_watch_dialog)
        self.watch_toggle_act.triggered.connect(self.toggle_watch_visible)
        export_act.triggered.connect(self.open_export_dialog)
        import_act.triggered.connect(self.open_import_dialog)
        self.toggle_act.triggered.connect(self.toggle_visibility)
        self.master_toggle_act.triggered.connect(self.toggle_master_visibility)
        self.us_basis_act.triggered.connect(self.toggle_us_return_basis)
        self.us_name_act.triggered.connect(self.toggle_us_name_mode)
        reset_act.triggered.connect(self.reset_positions)
        watch_reset_act.triggered.connect(self.reset_watch_positions)
        gather_act.triggered.connect(self.gather_to_master_screen)
        group_move_act.triggered.connect(self.start_group_move)
        self.autostart_act.triggered.connect(self.toggle_autostart)
        memo_act.triggered.connect(self.open_memo_dialog)
        memo_list_act.triggered.connect(self.open_stock_memo_list_dialog)
        help_act.triggered.connect(self.open_help_dialog)
        restart_act.triggered.connect(self.restart_app)
        quit_act.triggered.connect(self.app.quit)

        # ── 최상위: 자주 쓰는 토글 ──
        menu.addAction(self.toggle_act)          # 전체 위젯 숨기기/표시
        menu.addAction(self.master_toggle_act)   # 자산 숨기기/표시
        menu.addAction(self.watch_toggle_act)    # 관심종목 켜기/끄기
        menu.addSeparator()

        # ── 보유종목 · 관심종목 — 추가/관리는 하위 메뉴로 묶음 ──
        stock_menu = menu.addMenu("📈   보유종목")
        stock_menu.setStyleSheet(TRAY_MENU_STYLE)
        stock_menu.addAction(add_act)
        stock_menu.addAction(manage_act)
        stock_menu.addAction(account_act)
        watch_menu = menu.addMenu("⭐   관심종목")
        watch_menu.setStyleSheet(TRAY_MENU_STYLE)
        watch_menu.addAction(watch_add_act)
        watch_menu.addAction(watch_manage_act)
        menu.addSeparator()

        # ── 화면 정렬 · 설정 ──
        layout_menu = menu.addMenu("📐   화면 정렬")
        layout_menu.setStyleSheet(TRAY_MENU_STYLE)
        layout_menu.addAction(reset_act)
        layout_menu.addAction(watch_reset_act)
        layout_menu.addAction(gather_act)
        layout_menu.addAction(group_move_act)
        settings_menu = menu.addMenu("⚙️   설정")
        settings_menu.setStyleSheet(TRAY_MENU_STYLE)
        settings_menu.addAction(self.us_basis_act)
        settings_menu.addAction(self.us_name_act)
        settings_menu.addAction(export_act)
        settings_menu.addAction(import_act)
        if autostart_supported():
            self.autostart_act.setChecked(is_autostart_enabled())
            settings_menu.addAction(self.autostart_act)
        menu.addSeparator()

        # ── 메모 ──
        menu.addAction(memo_act)
        menu.addAction(memo_list_act)
        menu.addSeparator()

        # ── 도움말 · 재시작 · 종료 ──
        menu.addAction(help_act)
        menu.addAction(restart_act)
        menu.addAction(quit_act)

        self.context_menu = menu   # 마스터 위젯 우클릭에서도 같은 메뉴 재사용
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason):
        # 트레이 아이콘 좌클릭(Trigger) 시 표시/숨김 빠른 토글
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_visibility()

    def _show_context_menu(self, global_pos):
        # 마스터 위젯 우클릭 → 트레이와 동일한 컨텍스트 메뉴를 커서 위치에 표시
        self.context_menu.popup(global_pos)

    @staticmethod
    def _make_tray_icon() -> QIcon:
        # assets/Pinstock.ico 를 우선 사용. 못 찾으면 기존 파란 원+₩ 폴백.
        icon = _resolve_app_icon()
        if not icon.isNull():
            return icon
        px = QPixmap(32, 32)
        px.fill(QColor(0, 0, 0, 0))
        p = QPainter(px)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QBrush(QColor(C["blue"])))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(1, 1, 30, 30)
        p.setFont(QFont("Malgun Gothic",14, QFont.Weight.Bold))
        p.setPen(QPen(QColor(C["bg"])))
        p.drawText(px.rect(), Qt.AlignmentFlag.AlignCenter, "₩")
        p.end()
        return QIcon(px)

    # ── 설정 파일 ──────────────────────────────────────────────────────────
    # 스키마 변천:
    #   v1 (구버전): JSON 루트가 list — 종목 dict 의 배열
    #   v2 (현재):   JSON 루트가 dict — {"stocks": [...], "master": {"visible": bool, "pos": [x,y]|null}}
    # 로드는 둘 다 받아주고, 저장은 항상 v2 로 한다 (한 번 저장되면 자동 마이그레이트).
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
            # 한국어 Windows 콘솔은 cp949 라 em-dash 같은 문자는 UnicodeEncodeError 를
            # 낸다. 하필 보호 경로라 로그 한 줄 때문에 가드가 깨지면 안 된다 — ASCII 만.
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
            # v1 → 종목만 있음, 마스터 설정은 기본값
            self.stocks = normalize_stocks_schema(data)
        elif isinstance(data, dict):
            self.stocks = normalize_stocks_schema(data.get("stocks", []) or [])
            # 계좌는 있는 그대로 담아만 둔다 — 무효 항목 제거·기본 계좌 생성·고아
            # 보유분 회수는 로드가 끝난 뒤 _reconcile_accounts() 가 한 번에 처리한다.
            self.accounts = data.get("accounts") or []
            self.account_filter = data.get("selected_account") or ACCOUNT_FILTER_ALL
            self.watchlist = normalize_watchlist_schema(data.get("watchlist", []) or [])
            self.watch_tags = normalize_tags(data.get("watch_tags", []) or [])
            prune_watch_tags(self.watchlist, self.watch_tags)
            # 확대 팝업 표시 설정 — 공유 dict 를 제자리 갱신(참조 유지).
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
            self.watch_group_state = self._parse_watch_group_state(data.get("watch_group_state"))
            master = data.get("master") or {}
            self.master_visible = bool(master.get("visible", True))
            pos = master.get("pos")
            if isinstance(pos, list) and len(pos) == 2:
                try:
                    self.master_pos = [int(pos[0]), int(pos[1])]
                except (TypeError, ValueError):
                    self.master_pos = None
            self.assets_hidden = bool(data.get("assets_hidden", False))
            self.watch_visible = bool(data.get("watch_visible", True))
            self.us_return_basis = "usd" if data.get("us_return_basis") == "usd" else "krw"
            set_us_name_mode(data.get("us_name_mode", "name"))
            self.memo = normalize_memo(data.get("memo"))
            self.stock_memos = normalize_stock_memos(data.get("stock_memos"))
            try:
                opacity = float(data.get("popover_opacity", 1.0))
                # Windows 는 10–100% 까지 허용 (macOS 는 자체적으로 60% 미만은 60% 로 clamp).
                self.popover_opacity = max(0.1, min(1.0, opacity))
            except (TypeError, ValueError):
                self.popover_opacity = 1.0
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

    def _reconcile_accounts(self):
        """계좌 불변식을 다시 세운다 — 보유 목록이 바뀐 뒤/저장 직전에 호출.

        메모리만 만지고 파일은 건드리지 않으므로 저장이 막힌 세션에서도 안전하다.
        idempotent 라 몇 번을 불러도 계좌 id 나 uid 가 갈리지 않는다.
        """
        self.accounts = ensure_accounts(self.stocks, self.accounts)
        # 계좌가 지워졌으면 필터를 '전체'로 되돌린다 (그대로 두면 빈 화면이 된다).
        self.account_filter = normalize_account_filter(self.account_filter, self.accounts)

    def _holding(self, uid: str) -> dict | None:
        """uid 로 보유 항목을 찾는다. code 로 찾으면 같은 종목을 가진 다른 계좌의
        보유분을 집을 수 있어, 위젯에서 오는 요청은 항상 uid 로 받는다."""
        return next((s for s in self.stocks if s.get("uid") == uid), None)

    def _save_config(self):
        # 계좌 정합은 저장 가드보다 먼저 — 파일을 만지지 않으므로 보호 대상이 아니고,
        # 로드 실패 세션에서도 메모리 상태는 일관되게 유지하는 편이 낫다.
        self._reconcile_accounts()
        # 로드에 실패한 세션은 메모리가 '빈 기본값'이다. 여기서 저장하면 원본이
        # 그 빈 상태로 덮여 영구 유실된다 — 위젯 위치를 잃는 편이 훨씬 낫다.
        if self.config_load_failed:
            print("[save] skipped: config load failed this session (protecting original file)")
            return
        # normalize_stock_schema 는 새 dict 를 반환하므로 self.stocks 를 통째로
        # 재대입하면 위젯의 data 객체와 identity 가 끊긴다 → 이후 우클릭 수정이
        # 옛 객체(widget.data)에만 반영되고, 여기서 저장되는 self.stocks(새 객체)에는
        # 반영되지 않아 재시작 시 유실된다. 각 dict 를 제자리 갱신해 동일 객체를 유지.
        for s in self.stocks:
            norm = normalize_stock_schema(s)
            s.clear()
            s.update(norm)
        self.watchlist = normalize_watchlist_schema(self.watchlist)
        self.watch_tags = normalize_tags(self.watch_tags)
        self.memo = normalize_memo(self.memo)
        self.stock_memos = normalize_stock_memos(self.stock_memos)
        self._snapshot_watch_group_state()   # 현재 그룹 위치/고정 상태 반영
        data = {
            "stocks": self.stocks,
            "accounts": self.accounts,
            "selected_account": self.account_filter,
            "watchlist": self.watchlist,
            "watch_tags": self.watch_tags,
            "watch_ma": self.watch_ma,
            "watch_group_state": self.watch_group_state,
            "master": {
                "visible": self.master_visible,
                "pos": self.master_pos,
            },
            "assets_hidden": self.assets_hidden,
            "watch_visible": self.watch_visible,
            "us_return_basis": self.us_return_basis,
            "us_name_mode": get_us_name_mode(),
            "popover_opacity": self.popover_opacity,
            "memo": self.memo,
            "stock_memos": self.stock_memos,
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

    def save_positions(self):
        for s in self.stocks:
            w = self.widgets.get(s["uid"])
            if w:
                pos = w.pos()
                s["pos"] = [pos.x(), pos.y()]
        self._snapshot_watch_group_state()   # 관심 그룹 위치/고정 상태
        if self.master_widget:
            mpos = self.master_widget.pos()
            self.master_pos = [mpos.x(), mpos.y()]
        self._save_config()

    # ── 위젯 생성 ──────────────────────────────────────────────────────────
    def _spawn_all(self):
        self.uniform_w = self._calc_uniform_width()
        visible_idx = 0
        for s in self.stocks:
            default_x = 60
            default_y = 60 + visible_idx * (StockWidget.COMPACT_H + 12)
            self._spawn_widget(s, default_x, default_y, stagger_idx=visible_idx)
            if self._is_stock_visible(s):
                visible_idx += 1
        self._sync_pollers()
        self._sync_fx_timer()
        self._spawn_master()

    # ── 관심 그룹 위젯 ─────────────────────────────────────────────────────
    @staticmethod
    def _parse_watch_group_state(raw) -> dict:
        """저장된 watch_group_state 를 검증해 {key: {pos, pinned}} 로 정규화."""
        out: dict = {}
        if not isinstance(raw, dict):
            return out
        for key, val in raw.items():
            if not isinstance(val, dict):
                continue
            entry: dict = {}
            pos = val.get("pos")
            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                try:
                    entry["pos"] = [int(pos[0]), int(pos[1])]
                except (TypeError, ValueError):
                    pass
            entry["pinned"] = bool(val.get("pinned", False))
            out[str(key)] = entry
        return out

    def _snapshot_watch_group_state(self):
        """현재 떠 있는 그룹 위젯의 위치/고정 상태를 watch_group_state 에 반영."""
        for key, w in self.watch_groups.items():
            pos = w.pos()
            entry = self.watch_group_state.setdefault(key, {})
            entry["pos"] = [pos.x(), pos.y()]
            entry["pinned"] = bool(w.pinned)

    def _compute_watch_groups(self) -> list[dict]:
        """watchlist + 태그 레지스트리로 표시할 그룹 목록을 만든다.
        태그 등록 순서대로, 보이는 멤버가 있는 태그만. 마지막에 '태그 없음' 그룹."""
        tag_ids = {t["id"] for t in self.watch_tags}
        members: dict[str, list] = {t["id"]: [] for t in self.watch_tags}
        members[_UNTAGGED_KEY] = []
        for item in self.watchlist:
            if not self._is_watch_visible(item):
                continue
            tag = item.get("tag") or ""
            key = tag if tag in tag_ids else _UNTAGGED_KEY
            members[key].append(item)

        groups: list[dict] = []
        for t in self.watch_tags:
            if members[t["id"]]:
                groups.append({"key": t["id"], "title": t["name"],
                               "color": t["color"], "members": members[t["id"]]})
        if members[_UNTAGGED_KEY]:
            groups.append({"key": _UNTAGGED_KEY, "title": _UNTAGGED_TITLE,
                           "color": C["surface2"], "members": members[_UNTAGGED_KEY]})
        return groups

    def _spawn_watch_group(self, g: dict, idx: int, stagger_base: int) -> TagGroupWidget:
        """그룹 위젯 하나를 생성·배치·표시한다 (저장된 위치/고정 복원)."""
        key = g["key"]
        st = self.watch_group_state.get(key, {})
        w = TagGroupWidget(
            key, g["title"], g["color"], g["members"],
            width=self.uniform_watch_w,
            pinned=bool(st.get("pinned", False)),
            stagger_base=stagger_base,
            ma_settings=self.watch_ma,
            pin_controller=self.watch_pin_controller,
        )
        w.pin_toggled.connect(self._on_watch_group_pin_toggled)
        w.manage_requested.connect(self.open_manage_watch_dialog)
        pos = st.get("pos")
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            w.move(int(pos[0]), int(pos[1]))
        else:
            nx, ny = self._default_watch_group_pos(idx)
            w.move(nx, ny)
        w.setWindowOpacity(self.popover_opacity)
        # 보유 위젯과 동일 — 투명도 낮으면 생성 시점부터 클릭 통과로
        if self._is_click_through_opacity(self.popover_opacity):
            w.setWindowFlag(Qt.WindowType.WindowTransparentForInput, True)
        if not self.is_hidden and self.watch_visible:
            w.show()
        return w

    @staticmethod
    def _watch_group_members_match(widget: TagGroupWidget, g: dict) -> bool:
        """그룹 위젯의 멤버 구성(코드/순서)이 목표와 동일한지. 색/이름은 보지 않는다."""
        cur = [str(it.get("code")) for it in widget.items]
        new = [str(it.get("code")) for it in g["members"]]
        return cur == new

    def _sync_watch_groups(self):
        """변경된 태그 그룹만 손대고 나머지는 유지한다 (불필요한 재조회·깜빡임 방지).
        - 멤버 구성이 바뀐 그룹: 재생성(재시작·재조회)
        - 멤버는 그대로고 태그 색/이름만 바뀐 그룹: 헤더만 제자리 갱신(재조회 X)
        - 완전히 동일한 그룹: 그대로 둠
        추가/태그변경/필터/로드 모두 이 경로를 쓴다."""
        self._snapshot_watch_group_state()
        self.uniform_watch_w = self._calc_uniform_watch_width()
        desired = self._compute_watch_groups()
        desired_keys = {g["key"] for g in desired}

        # 더 이상 없는 그룹은 닫는다
        for key in list(self.watch_groups):
            if key not in desired_keys:
                w = self.watch_groups.pop(key)
                w.close()
                w.deleteLater()

        stagger = 0
        for idx, g in enumerate(desired):
            key = g["key"]
            existing = self.watch_groups.get(key)
            if existing is not None and self._watch_group_members_match(existing, g):
                # 멤버 동일 → 색/이름만 달라졌으면 헤더만 갱신(재조회 없음)
                if existing.title != g["title"] or existing.color != g["color"]:
                    existing.set_appearance(g["title"], g["color"])
                continue
            # 멤버가 바뀜(또는 신규) → 그 그룹만 재생성
            if existing is not None:
                existing.close()
                existing.deleteLater()
            self.watch_groups[key] = self._spawn_watch_group(g, idx, stagger)
            stagger += len(g["members"])

    def _on_watch_group_pin_toggled(self, key: str, pinned: bool):
        self.watch_group_state.setdefault(key, {})["pinned"] = bool(pinned)
        self._save_config()

    def _compact_visible_widgets(self):
        if not self.widgets:
            return
        visible = [s for s in self.stocks if self._is_stock_visible(s)]
        if not visible:
            return
        anchor_widget = None
        for s in visible:
            w = self.widgets.get(s["uid"])
            if w:
                anchor_widget = w
                break
        anchor_pos = anchor_widget.pos() if anchor_widget else None
        anchor_screen = (
            QApplication.screenAt(anchor_widget.frameGeometry().center())
            if anchor_widget else None
        )
        base_x = anchor_pos.x() if anchor_pos else 60
        base_y = anchor_pos.y() if anchor_pos else 60
        top_y = None
        for s in self.stocks:
            if s.get("hidden", False):
                continue
            w = self.widgets.get(s["uid"])
            if not w:
                continue
            screen = QApplication.screenAt(w.frameGeometry().center())
            if anchor_screen is not None and screen is not anchor_screen:
                continue
            y = w.pos().y()
            top_y = y if top_y is None else min(top_y, y)
        if top_y is not None:
            base_y = top_y
        # GAP은 reset_positions()의 같은 column 내 세로 간격(4)과 일치해야
        # 필터 변경 후에도 위치 초기화로 맞춘 간격이 유지된다.
        gap = 4
        y = base_y
        for s in visible:
            w = self.widgets.get(s["uid"])
            if not w:
                continue
            x = base_x
            w.move(x, y)
            s["pos"] = [x, y]
            y += w.height() + gap

    def _schedule_visible_widgets_reflow(self):
        """프리/애프터 가격 표시 여부로 위젯 높이가 바뀌면 현재 컬럼을 재정렬한다."""
        if self._layout_reflow_pending:
            return
        self._layout_reflow_pending = True
        QTimer.singleShot(0, self._reflow_visible_widgets)

    def _reflow_visible_widgets(self):
        self._layout_reflow_pending = False
        if self.is_hidden or not self.widgets:
            return

        GAP = 4
        COLUMN_TOLERANCE = 12

        groups: dict = {}
        for s in self.stocks:
            if not self._is_stock_visible(s):
                continue
            w = self.widgets.get(s["uid"])
            if not w or not w.isVisible():
                continue
            screen = QApplication.screenAt(w.frameGeometry().center()) or QApplication.primaryScreen()
            groups.setdefault(screen, []).append((s, w))

        for _screen, items in groups.items():
            columns: list[list[tuple[dict, StockWidget]]] = []
            column_xs: list[int] = []

            for s, w in sorted(items, key=lambda item: (item[1].x(), item[1].y())):
                matched_idx = None
                for i, x in enumerate(column_xs):
                    if abs(w.x() - x) <= COLUMN_TOLERANCE:
                        matched_idx = i
                        break
                if matched_idx is None:
                    column_xs.append(w.x())
                    columns.append([])
                    matched_idx = len(columns) - 1
                columns[matched_idx].append((s, w))

            for column in columns:
                column.sort(key=lambda item: item[1].y())
                if not column:
                    continue
                x = column[0][1].x()
                y = min(w.y() for _s, w in column)
                for s, w in column:
                    w.move(x, y)
                    s["pos"] = [x, y]
                    y += w.height() + GAP

        self._save_config()

    def _spawn_widget(self, stock: dict, def_x=60, def_y=60, stagger_idx: int = 0):
        w = StockWidget(stock, width=self.uniform_w, stagger_idx=stagger_idx)
        w.deleted.connect(self._on_delete)
        w.edited.connect(self._on_edited)
        w.buy_requested.connect(self._on_buy_requested)
        w.memo_requested.connect(self.open_stock_memo_dialog)
        w.price_updated.connect(lambda _: self._recompute_master())
        w.price_fetched.connect(self._relay_price)
        w.chart_fetched.connect(self._relay_chart)
        w.dragged.connect(self._on_widget_dragged)
        w.drag_finished.connect(self._on_widget_drag_finished)
        w.layout_changed.connect(lambda _: self._schedule_visible_widgets_reflow())
        w.set_accounts(self.accounts)
        w.set_account_color(self._account_bar_color(stock))
        w.set_usd_krw_rate(self.usd_krw_rate)
        w.set_us_return_basis(self.us_return_basis)
        # 우클릭 '차트 보기' — 관심종목 확대 차트 설정·고정 조율자를 함께 쓴다
        w.set_chart_context(self.watch_ma, self.watch_pin_controller)

        pos = stock.get("pos", [def_x, def_y])
        w.move(pos[0], pos[1])
        w.setWindowOpacity(self.popover_opacity)
        # 투명도 50% 이하면 클릭이 통과되는 모드로 (show 전이라 flag 만 set 해두면 됨)
        if self._is_click_through_opacity(self.popover_opacity):
            w.setWindowFlag(Qt.WindowType.WindowTransparentForInput, True)
        # 종목별 hidden 표시 + 시장 필터 + 전체 숨김 상태를 함께 고려
        if self._is_stock_visible(stock) and not self.is_hidden:
            w.show()
        self.widgets[stock["uid"]] = w

    def _sync_pollers(self):
        """시세 폴링은 code 당 1개만 — 같은 종목을 여러 계좌가 보유해도 API 호출은
        늘지 않는다. 종목 순서상 첫 위젯이 폴러가 되고 나머지는 중계로 받는다.

        폴러가 삭제되면 다음 위젯이 여기서 승계한다 — "삭제한 종목의 폴러를 끈다"가
        아니라 "종목마다 폴러가 정확히 하나 있게 만든다"로 생각할 것."""
        leaders: set[str] = set()
        for s in self.stocks:
            w = self.widgets.get(s["uid"])
            if not w:
                continue
            code = s["code"]
            w.set_polling(code not in leaders)
            leaders.add(code)

    def _relay_price(self, code: str, result: dict):
        """폴러가 받아온 시세를 같은 종목의 다른 계좌 위젯에 뿌린다."""
        for w in self.widgets.values():
            if not w.is_polling and w.data.get("code") == code:
                w.apply_price_result(result)

    def _relay_chart(self, code: str, data):
        for w in self.widgets.values():
            if not w.is_polling and w.data.get("code") == code:
                w.apply_chart_data(data)

    def _on_edited(self, uid: str):
        """개별 위젯에서 평단가/수량/계좌를 수정한 경우. 저장 + 마스터 갱신."""
        before = self._account_snapshot()
        w = self.widgets.get(uid)
        if w is not None and w.prev_account_id:
            before[uid] = w.prev_account_id
            w.prev_account_id = ""
        if not self._settle_account_moves(before) and w is not None:
            # 합치기를 취소했으면 위젯이 들고 있는 dict 도 원래 계좌로 돌아가 있다
            w.data["account_id"] = before.get(uid, w.data.get("account_id"))
        # 다른 계좌로 옮겼으면 지금 보고 있는 계좌에서 빠질 수 있다
        self._apply_visibility()
        self._save_config()
        self._recompute_master()

    def _on_buy_requested(self, uid: str):
        stock = self._holding(uid)
        widget = self.widgets.get(uid)
        if not stock or not widget:
            return

        current_price = widget.current_price
        if not current_price:
            result = fetch_quote_for_stock(stock)
            if result:
                current_price = float(result["price"])
                widget.current_price = current_price
        if not current_price:
            notify(
                None,
                "현재가 없음",
                "현재가를 확인할 수 없어 예상 평단가를 계산할 수 없습니다.",
            )
            return
        if is_us_stock(stock) and not self.usd_krw_rate:
            rate_result = fetch_usd_krw_rate()
            if rate_result:
                self.usd_krw_rate = float(rate_result["rate"])
                for w in self.widgets.values():
                    w.set_usd_krw_rate(self.usd_krw_rate)

        dlg = BuyPreviewDialog(
            stock=copy.deepcopy(stock),
            current_price=current_price,
            usd_krw_rate=self.usd_krw_rate,
        )
        if not dlg.exec():
            return

        updated = dlg.get_data()
        stock["avg_price"] = updated["avg_price"]
        stock["quantity"] = updated["quantity"]
        if "buy_exchange_rate" in updated:
            stock["buy_exchange_rate"] = updated["buy_exchange_rate"]
        else:
            stock.pop("buy_exchange_rate", None)

        widget.data.update(stock)
        widget._update_detail(current_price)
        self._save_config()
        self._recompute_master()

    # ── 마스터 위젯 생성/표시 ─────────────────────────────────────────────
    def _spawn_master(self):
        if self.master_widget is None:
            self.master_widget = MasterWidget(width=self.uniform_w)
            self.master_widget.set_opacity(self.popover_opacity)
            self.master_widget.opacity_changed.connect(self._on_opacity_changed)
            self.master_widget.market_filter_changed.connect(self._on_market_filter_changed)
            self.master_widget.account_filter_changed.connect(self._on_account_filter_changed)
            self.master_widget.context_menu_requested.connect(self._show_context_menu)
            self.master_widget.set_market_filter(self.market_filter)
            self.master_widget.set_accounts(self.accounts)
            self.master_widget.set_account_filter(self.account_filter)
            # 시작 시 저장된 투명도가 임계치 이하면 show 전에 미리 click-through 활성화
            # (슬라이더는 별도 윈도우라 영향 없음).
            if self._is_click_through_opacity(self.popover_opacity):
                self.master_widget.setWindowFlag(
                    Qt.WindowType.WindowTransparentForInput, True
                )

        # 위치: 저장된 위치가 있으면 사용, 없으면 종목 위젯들 위에 적당히 둠
        if self.master_pos:
            self.master_widget.move(self.master_pos[0], self.master_pos[1])
        else:
            self.master_widget.move(60, 20)

        # 마스터 위젯은 전체 숨김이 아닌 한 항상 보이고, master_visible 은
        # 데이터 마스킹 여부로만 작용.
        if self.is_hidden:
            self.master_widget.hide()
        else:
            self.master_widget.show()
        self.master_widget.set_assets_hidden(not self.master_visible)

        # 마스터 자체에 저장된 투명도 적용 (set_opacity는 슬라이더만 동기화함)
        self.master_widget.setWindowOpacity(self.popover_opacity)

        # 초기 표시: 현재가 아직 없으면 0/─ 으로 둠 → 30초 이내 자동 갱신
        self._recompute_master()

    # ── 투명도 동기화 ─────────────────────────────────────────────────────
    # 이 임계값 이하면 종목 위젯이 클릭 통과 모드로 (MasterWidget.LOCK_THRESHOLD 와 일치).
    CLICK_THROUGH_OPACITY = 0.5

    def _is_click_through_opacity(self, opacity: float) -> bool:
        return opacity <= self.CLICK_THROUGH_OPACITY

    def _apply_opacity_to_all(self, opacity: float):
        """마스터 + 모든 종목/관심 그룹 위젯에 동일 투명도 적용."""
        if self.master_widget:
            self.master_widget.setWindowOpacity(opacity)
        for w in self.widgets.values():
            w.setWindowOpacity(opacity)
        for w in self.watch_groups.values():
            w.setWindowOpacity(opacity)
        # 메모창도 같은 투명도를 따른다 (단, 입력해야 하므로 click-through 대상은 아님).
        if self._memo_dialog is not None and self._memo_dialog.isVisible():
            self._memo_dialog.set_opacity(opacity)
        for dlg in self._stock_memo_dialogs.values():
            if dlg is not None and dlg.isVisible():
                dlg.set_opacity(opacity)
        if self._memo_list_dialog is not None and self._memo_list_dialog.isVisible():
            self._memo_list_dialog.set_opacity(opacity)

    def _apply_click_through(self, opacity: float):
        """종목 위젯 + 관심 그룹 위젯 + 마스터 카드에 OS-레벨 click-through 토글.
        슬라이더는 별도 top-level 윈도우라 마스터가 통과 상태여도 그대로 조작 가능,
        자물쇠 오버레이는 항상 WindowTransparentForInput 라 변동 없음.
        관심 그룹도 통과 대상에 포함 — 단, 통과 모드에선 클릭 펼침/고정·hover 확대가
        막히므로 고정해 둔 그룹만 펼쳐진 채 표시된다."""
        enabled = self._is_click_through_opacity(opacity)
        flag = Qt.WindowType.WindowTransparentForInput

        targets = list(self.widgets.values()) + list(self.watch_groups.values())
        if self.master_widget:
            targets.append(self.master_widget)

        for w in targets:
            if bool(w.windowFlags() & flag) == enabled:
                continue
            # 플래그 변경은 윈도우를 재생성하므로 위치/표시를 복원해줘야 한다.
            was_visible = w.isVisible()
            pos = w.pos()
            w.setWindowFlag(flag, enabled)
            w.move(pos)
            if was_visible:
                w.show()

    def _on_opacity_changed(self, opacity: float):
        self.popover_opacity = opacity
        # 투명도 자체는 즉시 반영 (가벼움).
        self._apply_opacity_to_all(opacity)
        # click-through 토글(setWindowFlag 로 윈도우 재생성)과 디스크 저장은
        # 슬라이더가 멈춘 뒤로 미뤄 50% 경계에서의 멈칫을 제거.
        self._opacity_settle_timer.start(180)

    def _on_opacity_settle(self):
        self._apply_click_through(self.popover_opacity)
        # 클릭 통과 구간으로 내려가면 묶어 둬도 옮길 수 없다 — 강조만 남지 않게 푼다
        if self._is_click_through_opacity(self.popover_opacity):
            self.clear_widget_selection()
        self._save_config()

    def _master_toggle_text(self) -> str:
        return "💰   자산 숨기기" if self.master_visible else "💰   자산 표시하기"

    def toggle_master_visibility(self):
        """마스터 위젯의 자산 데이터 표시 ↔ 마스킹 토글. 위젯 자체는 그대로 둔다
        (macOS '자산 정보 숨기기' 와 같은 동작)."""
        self.master_visible = not self.master_visible
        if self.master_widget:
            self.master_widget.set_assets_hidden(not self.master_visible)
        self.master_toggle_act.setText(self._master_toggle_text())
        self._save_config()

    def toggle_autostart(self):
        """시스템 시작(로그인) 시 자동 실행 등록/해제. 실제 반영된 상태로
        체크박스를 동기화한다 (레지스트리 쓰기 실패 시 원복)."""
        desired = self.autostart_act.isChecked()
        applied = set_autostart(desired)
        self.autostart_act.setChecked(applied)

    def _recompute_master(self):
        """모든 종목 위젯의 current_price 를 모아 마스터 4지표 및 보유 종목 상세를 갱신."""
        if not self.master_widget:
            return
        if not self.stocks:
            self.master_widget.clear_metrics()
            return

        # 시세는 계좌와 무관한 시장 데이터라 계속 code 키다. 위젯은 uid 키지만
        # 같은 종목의 보유분끼리는 같은 값이라 어느 쪽을 담아도 결과가 같다.
        current_prices = {
            w.data["code"]: w.current_price
            for w in self.widgets.values()
            if w.current_price
        }
        # 요약은 화면에 보이는 것의 합 — 두 필터를 다 통과한 종목만 더한다.
        totals = portfolio_totals(
            [s for s in self.stocks
             if self._matches_market_filter(s)
             and stock_in_account(s, self.account_filter)],
            current_prices=current_prices,
            usd_krw_rate=self.usd_krw_rate,
        )
        self.master_widget.update_metrics(totals["total_invest"], totals["total_eval"])
        self.master_widget.update_holdings(totals["holdings"])

    def _fetch_usd_krw_rate(self):
        result = fetch_usd_krw_rate()
        if not result:
            return
        self.usd_krw_rate = float(result["rate"])
        for w in self.widgets.values():
            w.set_usd_krw_rate(self.usd_krw_rate)
        self._recompute_master()

    def _sync_fx_timer(self):
        if any(is_us_stock(s) for s in self.stocks):
            if not self.fx_timer.isActive():
                self.fx_timer.start(60_000)
            if self.usd_krw_rate is None:
                self._fetch_usd_krw_rate()
        else:
            self.fx_timer.stop()
            self.usd_krw_rate = None
            for w in self.widgets.values():
                w.set_usd_krw_rate(None)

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
        # 다이얼로그는 깊은 복사본을 다루므로 결과를 원본 dict 에 제자리로 옮긴다.
        # 통째로 갈아끼우면 widget.data 와 identity 가 끊겨, 이후 위젯에서 한 수정이
        # 저장되는 self.stocks 에 반영되지 않는다.
        result = {s["uid"]: s for s in dlg.get_stocks() if s.get("uid")}
        kept: list[dict] = []
        for s in self.stocks:
            moved = result.get(s.get("uid"))
            if moved is None:
                # 계좌를 지우면서 소속 종목도 함께 지운 경우
                w = self.widgets.pop(s["uid"], None)
                if w:
                    w.close()
                continue
            s["account_id"] = moved.get("account_id", s.get("account_id"))
            kept.append(s)
        self.stocks = kept
        # 메모창은 종목 단위 — 그 종목을 아무 계좌도 들고 있지 않을 때만 닫는다.
        live_codes = {s["code"] for s in self.stocks}
        for code in [c for c in self._stock_memo_dialogs if c not in live_codes]:
            dlg_memo = self._stock_memo_dialogs.pop(code, None)
            if dlg_memo is not None:
                dlg_memo.close()
        self._reconcile_accounts()
        # 계좌를 지우며 '다른 계좌로 이동'을 골랐을 때 대상 계좌에 같은 종목이
        # 이미 있으면 여기서 합쳐진다.
        self._settle_account_moves(before)
        self._sync_pollers()          # 폴러였던 보유분이 사라졌으면 남은 위젯이 승계
        self._sync_accounts_to_widgets()
        self._apply_visibility()
        self._sync_fx_timer()
        self._apply_uniform_width()
        self._save_config()
        self._recompute_master()
        self._refresh_memo_list_if_open()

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
        # 있던 항목에 흡수돼야 위젯이 엉뚱한 자리로 옮겨 가지 않는다.
        unmoved = {s["uid"] for s in self.stocks
                   if before.get(s["uid"]) == s.get("account_id")}
        self.stocks, records = merge_account_duplicates(self.stocks,
                                                        preferred_uids=unmoved)
        live = {s["uid"] for s in self.stocks}
        for uid in [u for u in self.widgets if u not in live]:
            self.widgets.pop(uid).close()
        # 흡수한 쪽 위젯은 평단가/수량이 바뀌었으니 다시 그린다
        for rec in records:
            w = self.widgets.get(rec["kept_uid"])
            if w is not None and w.current_price:
                w._update_detail(w.current_price)
        self._sync_pollers()
        self._apply_uniform_width()
        return True

    def _sync_accounts_to_widgets(self):
        """계좌 목록이 바뀌면 위젯과 마스터에도 알린다.

        위젯은 우클릭 수정 창의 계좌 선택 행에, 마스터는 계좌 필터 줄에 쓴다.
        계좌가 1개로 줄면 마스터가 그 줄을 도로 접는다."""
        for w in self.widgets.values():
            w.set_accounts(self.accounts)
        self._sync_account_bars()
        if self.master_widget:
            self.master_widget.set_accounts(self.accounts)
            self.master_widget.set_account_filter(self.account_filter)

    def _default_account_for_add(self) -> str:
        """새 종목이 들어갈 기본 계좌 — 지금 보고 있는 계좌, '전체'면 첫 계좌."""
        if any(a.get("id") == self.account_filter for a in self.accounts):
            return self.account_filter
        return self.accounts[0]["id"] if self.accounts else ""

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
        # 중복은 계좌 안에서만 따진다 — 다른 계좌가 같은 종목을 갖는 것은 정상이다.
        d["account_id"] = d.get("account_id") or self._default_account_for_add()
        if any(s["code"] == code and s.get("account_id") == d["account_id"]
               for s in self.stocks):
            notify(None, "알림", f"'{code}'는 이미 추가되어 있습니다.")
            return

        # 종목명 미리 조회
        result = fetch_quote_for_stock(d)
        if not result:
            notify(None, "조회 실패", f"종목코드 '{code}'를 찾을 수 없습니다.\n코드를 다시 확인해 주세요.")
            return

        d["name"] = result["name"]
        self.stocks.append(d)
        self._save_config()
        self._sync_fx_timer()

        # 새 종목명이 더 길면 모든 위젯 너비 재조정 (새 위젯도 이 값으로 생성됨)
        self._apply_uniform_width()

        # 새 위젯 위치: 현재 표시 필터에서 보이는 위젯들 아래.
        visible_count = sum(
            1 for s in self.stocks
            if s["uid"] in self.widgets and self._is_stock_visible(s)
        )
        ny = 60 + visible_count * (StockWidget.COMPACT_H + 12)
        self._spawn_widget(d, 60, ny, stagger_idx=0)
        self._sync_pollers()

        self._recompute_master()

        # 숨김 상태에서 새 종목을 추가한 경우 자동으로 표시 상태로 전환
        if self.is_hidden:
            self.toggle_visibility()

    # ── 관심종목 추가 ──────────────────────────────────────────────────────
    def open_add_watch_dialog(self):
        """관심종목 추가 — 보유와 독립. 평단가/수량 없이 코드·시장만 받는다.
        같은 종목이 보유에 있어도 관심에 따로 추가 가능(중복 검사는 관심목록 안에서만)."""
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
            notify(None, "조회 실패", f"종목코드 '{code}'를 찾을 수 없습니다.\n코드를 다시 확인해 주세요.")
            return

        d["name"] = result["name"]
        self.watchlist.append(d)
        self._save_config()
        # 태그 그룹 위젯 다시 구성 (새 종목이 속한 그룹에 반영)
        self._sync_watch_groups()

        # 관심종목이 꺼져 있었으면 새로 추가한 항목이 보이도록 자동으로 켠다
        if not self.watch_visible:
            self.toggle_watch_visible()
        # 숨김 상태에서 추가한 경우 자동으로 표시 상태로 전환
        if self.is_hidden:
            self.toggle_visibility()

    # ── 관심종목 일괄 관리 ──────────────────────────────────────────────────
    def open_manage_watch_dialog(self):
        """관심종목 일괄 관리 — 추가/삭제/표시/태그. 변경 후 태그 그룹을 재구성."""
        dlg = ManageWatchlistDialog(
            watchlist=copy.deepcopy(self.watchlist),
            tags=copy.deepcopy(self.watch_tags),
            ma_settings=dict(self.watch_ma),
            holdings=copy.deepcopy(self.stocks),
        )
        if not dlg.exec():
            return
        old_unit = self.watch_ma.get("candle_unit", "day")
        self.watchlist = normalize_watchlist_schema(dlg.get_watchlist())
        self.watch_tags = normalize_tags(dlg.get_tags())
        # 공유 dict 를 제자리 갱신 → 이미 떠 있는 관심 그룹 팝업도 다음 hover 부터 즉시 반영
        self.watch_ma.update(dlg.get_ma_settings())
        prune_watch_tags(self.watchlist, self.watch_tags)
        self._save_config()
        # 봉주기가 바뀌면 캔들 데이터 자체가 달라지므로 관심 그룹을 모두 재생성(재조회)한다.
        if self.watch_ma.get("candle_unit", "day") != old_unit:
            for _key in list(self.watch_groups):
                _w = self.watch_groups.pop(_key)
                _w.close()
                _w.deleteLater()
        self._sync_watch_groups()

        # 숨김 상태에서 변경한 경우 자동으로 표시 상태로 전환
        if self.is_hidden and self.watch_groups:
            self.toggle_visibility()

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
        # 예전 '앱 정보' 메뉴를 도움말로 흡수했다 — 업데이트 확인 콜백을 넘겨
        # 도움말 'Pinstock 정보' 섹션의 '🔄 업데이트 확인' 링크를 살린다.
        HelpDialog(on_check_update=self.open_update_dialog).exec()

    # ── 재시작 ────────────────────────────────────────────────────────────
    def restart_app(self):
        """같은 실행 명령으로 새로 띄우고 지금 프로세스는 종료한다.

        새 프로세스는 이 프로세스가 aboutToQuit 저장(save_positions)까지 마치고
        끝나기를 기다렸다가 뜬다 — core/restart.py. 새 프로세스를 못 띄웠으면
        종료하지 않는다: 그대로 끄면 사용자에겐 앱이 그냥 꺼진 것으로 보인다.
        macOS MacAppManager.restart_app 과 쌍.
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
    def open_update_dialog(self):
        # 수동 체크 — 다이얼로그가 직접 조회한다. 결과를 manager 에 반영하도록 콜백 전달.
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
        # 백그라운드 fetch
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

    # ── 종목 일괄 관리 ────────────────────────────────────────────────────
    def open_manage_dialog(self):
        # 평가손익 계산용 현재가 스냅샷
        # 시세는 계좌와 무관한 시장 데이터라 위젯이 uid 키여도 계속 code 키다.
        current_prices = {
            w.data["code"]: w.current_price
            for w in self.widgets.values()
            if w.current_price
        }
        dlg = ManageStocksDialog(
            stocks=copy.deepcopy(self.stocks),
            current_prices=current_prices,
            usd_krw_rate=self.usd_krw_rate,
            accounts=copy.deepcopy(self.accounts),
            account_filter=self.account_filter,
        )
        before = self._account_snapshot()
        if not dlg.exec():
            return
        new_stocks = dlg.get_stocks()
        new_stocks = normalize_stocks_schema(new_stocks)

        old_map = {s["uid"]: s for s in self.stocks}
        new_map = {s["uid"]: s for s in new_stocks}

        # 삭제된 보유분: 위젯 닫고 제거
        for uid in list(old_map):
            if uid not in new_map:
                w = self.widgets.pop(uid, None)
                if w:
                    w.close()

        # 추가된 보유분: 위젯 생성 (기본 위치) — 다수 추가 시 stagger로 분산
        added_idx = 0
        for s in new_stocks:
            if s["uid"] not in old_map:
                visible_count = sum(
                    1 for stock in new_stocks
                    if stock["uid"] in self.widgets and self._is_stock_visible(stock)
                )
                ny = 60 + visible_count * (StockWidget.COMPACT_H + 12)
                self._spawn_widget(s, 60, ny, stagger_idx=added_idx)
                added_idx += 1

        # 기존 보유분: 평단가/수량/hidden 변경 반영
        for s in new_stocks:
            uid = s["uid"]
            if uid in old_map and uid in self.widgets:
                w = self.widgets[uid]
                # self.stocks 항목(s)과 위젯 data 객체를 같은 객체로 재연결.
                # (in-place update 로는 self.stocks = new_stocks 이후 위젯 data 가
                #  옛 객체로 분리되어, 이후 개별 수정이 마스터/저장에 반영되지 않음)
                w.data = s
                if w.current_price:
                    w._update_detail(w.current_price)
                # hidden 상태와 현재 시장 필터를 함께 반영
                if self.is_hidden or not self._is_stock_visible(s):
                    w.hide()
                else:
                    w.show()

        # 순서 + 저장 + 너비 재계산
        self.stocks = new_stocks
        # 표에서 계좌를 옮겼을 수 있으므로 소속을 다시 검증하고, 한 계좌에 같은
        # 종목이 겹쳤으면 합친다.
        self._reconcile_accounts()
        self._settle_account_moves(before)
        self._sync_pollers()
        self._sync_fx_timer()
        self._apply_uniform_width()
        self._apply_filters()
        self._save_config()
        self._recompute_master()

        # 숨김 상태에서 변경된 종목이 있으면 자동으로 표시 상태로 전환
        if self.is_hidden and self.widgets:
            self.toggle_visibility()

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

        # 마스터 위젯과 동일한 4지표를 시트 하단에 포함시키기 위해 현재가 dict 전달
        # 시세는 계좌와 무관한 시장 데이터라 위젯이 uid 키여도 계속 code 키다.
        current_prices = {
            w.data["code"]: w.current_price
            for w in self.widgets.values()
            if w.current_price
        }

        try:
            export_stocks_to_excel(self.stocks, path, current_prices, self.usd_krw_rate,
                                   accounts=self.accounts)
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

        # 모드 선택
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

        # 미리보기 / 최종 확인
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

        # 적용 직전에 위치 저장 (병합 모드에서 기존 위치 보존하려면 최신 좌표가 필요)
        self.save_positions()

        # stocks.json 백업
        if os.path.exists(CONFIG_FILE):
            try:
                shutil.copy2(CONFIG_FILE, BACKUP_FILE)
            except Exception as e:
                print(f"[backup] 오류: {e}")

        # 새 stocks 리스트 구성
        if mode == "overwrite":
            # 계좌 구성까지 Excel 것으로 교체. 계좌 정보가 없는 파일이면 기존 계좌를
            # 그대로 두고 _reconcile_accounts 가 전 종목을 첫 계좌에 배정한다.
            if imported_accounts:
                self.accounts = imported_accounts
            new_stocks = normalize_stocks_schema(imported)   # pos 없음 → 다시 spawn 시 기본 위치
        else:
            self.accounts = merged_accounts
            by_key = {self._holding_key(s): s for s in self.stocks}
            new_stocks = []
            for s in imported:
                # 기존 항목이 있으면 pos 등 부가 정보 보존
                existing = by_key.get(self._holding_key(s))
                base = dict(existing or {})
                base.update(s)   # 평단가/수량/이름은 Excel 값으로 갱신
                if existing and existing.get("uid"):
                    # 병합은 기존 보유분의 평단가/수량 갱신이다. Excel 행마다 새로
                    # 발급된 uid 로 덮으면 같은 보유분이 매번 다른 항목이 돼 위젯
                    # 위치가 초기화된다.
                    base["uid"] = existing["uid"]
                new_stocks.append(base)
            # Excel 에 없는 기존 보유분은 뒤에 그대로 유지
            imported_keys = {self._holding_key(s) for s in imported}
            for s in self.stocks:
                if self._holding_key(s) not in imported_keys:
                    new_stocks.append(s)
            new_stocks = normalize_stocks_schema(new_stocks)

        self._rebuild_widgets(new_stocks)
        self._sync_accounts_to_widgets()

        notify(
            None, "가져오기 완료",
            f"총 {len(new_stocks)}개 종목이 적용되었습니다.\n"
            f"이전 데이터는 다음에 백업되었습니다:\n{BACKUP_FILE}"
        )

    # ── 종목 리스트 전체 교체 후 위젯 재구성 ─────────────────────────────
    def _rebuild_widgets(self, new_stocks: list[dict]):
        """기존 위젯을 모두 닫고 new_stocks 기준으로 위젯을 다시 생성한다."""
        self.clear_widget_selection()
        for w in list(self.widgets.values()):
            w.close()
        self.widgets.clear()

        self.stocks = normalize_stocks_schema(new_stocks)
        self._reconcile_accounts()
        # 위젯을 만들기 전에 환율부터 — 가져오기 전에 미국 주식이 하나도 없었으면
        # 환율 타이머가 꺼져 있어 usd_krw_rate 가 None 이다. 그대로 두면 현재환율이
        # 매수환율로 대체돼 환차손익이 계속 0 으로 보인다.
        self._sync_fx_timer()
        self.uniform_w = self._calc_uniform_width()

        for i, s in enumerate(self.stocks):
            default_x = 60
            default_y = 60 + i * (StockWidget.COMPACT_H + 12)
            self._spawn_widget(s, default_x, default_y, stagger_idx=i)
        self._sync_pollers()

        # 마스터 위젯도 새 너비/계좌 목록에 맞춰 갱신
        if self.master_widget:
            self.master_widget.set_uniform_width(self.uniform_w)
        self._sync_accounts_to_widgets()

        self._save_config()
        self._recompute_master()

        # 위치 정보가 없는 종목들이 있으면 자동으로 정렬
        if any("pos" not in s for s in self.stocks):
            self.reset_positions()

        if self.is_hidden and self.widgets:
            self.toggle_visibility()

    # ── 종목 삭제 ──────────────────────────────────────────────────────────
    def _on_delete(self, uid: str):
        target = self._holding(uid)
        if target is None:
            return
        self._selected_uids.discard(uid)
        code = target["code"]
        self.stocks = [s for s in self.stocks if s.get("uid") != uid]
        self.widgets.pop(uid, None)
        # 메모창은 종목 단위라, 다른 계좌가 같은 종목을 아직 들고 있으면 열어 둔다.
        if not any(s["code"] == code for s in self.stocks):
            memo_dlg = self._stock_memo_dialogs.pop(code, None)
            if memo_dlg is not None:
                memo_dlg.close()
        # 폴러였던 위젯이 사라졌으면 같은 종목의 남은 위젯이 승계한다
        self._sync_pollers()
        self._save_config()
        self._sync_fx_timer()
        # 가장 긴 종목이 삭제된 경우 남은 위젯들도 줄어들도록
        self._apply_uniform_width()
        self._recompute_master()
        self._refresh_memo_list_if_open()
