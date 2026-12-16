"""앱 내 도움말 다이얼로그.

좌측 카테고리 리스트 → 우측 본문 HTML. 콘텐츠는 모듈 상수에 임베드되어
있어 외부 리소스 없이 동작한다 (PyInstaller 번들에서도 그대로 표시됨).
"""

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView, QVBoxLayout, QHBoxLayout,
    QListWidget, QListWidgetItem, QTextBrowser, QPushButton,
)

from ..__version__ import __version__
from .frameless import FramelessDialog, FRAMELESS_CARD_STYLE
from ..ui_windows.theme import C, DIALOG_STYLE


# ─── 의존성 라이브러리 — (이름, 라이선스, 홈페이지 URL) ────────────────────
# 표기 의도: 사용자에게 어떤 라이브러리가 쓰였고 어느 라이선스인지 한눈에
# 보여주는 것. 라이선스 전문은 각 프로젝트 페이지에서 직접 확인하도록 안내.
# 'Pinstock 정보' 도움말 섹션(_about_section)에서 사용한다.
_DEPENDENCIES: list[tuple[str, str, str]] = [
    ("PyQt6",              "GPL v3 (또는 상용)", "https://www.riverbankcomputing.com/software/pyqt/"),
    ("Qt 6",               "LGPL v3",            "https://www.qt.io/"),
    ("requests",           "Apache 2.0",         "https://github.com/psf/requests"),
    ("openpyxl",           "MIT",                "https://openpyxl.readthedocs.io/"),
    ("certifi",            "MPL 2.0",            "https://github.com/certifi/python-certifi"),
    ("urllib3",            "MIT",                "https://github.com/urllib3/urllib3"),
    ("charset-normalizer", "MIT",                "https://github.com/jawah/charset_normalizer"),
    ("idna",               "BSD",                "https://github.com/kjd/idna"),
]

_APP_LICENSE_LINE = "MIT License — 자유롭게 사용·수정·재배포할 수 있습니다."


# ─── 카테고리별 본문 ─────────────────────────────────────────────────────────
# 각 항목 = (sidebar_label, body_h2, body_html)
# sidebar_label 은 좌측 리스트용 짧은 라벨, body_h2 는 우측 본문 상단 헤더.
# 두 텍스트를 분리해야 좌측은 컴팩트하게, 우측은 풍부한 제목으로 표시할 수 있다.
HELP_SECTIONS: list[tuple[str, str, str]] = [
    (
        "🚀  시작하기",
        "🚀 시작하기",
        """
        <p>Pinstock 은 한국·미국 주식의 현재가를 데스크탑에 항상 띄워두는 미니 위젯입니다.</p>
        <ul>
            <li><b>Windows</b>: 화면 우상단에 종목별 위젯이 세로로 정렬됩니다. 드래그로 어디든 옮길 수 있어요.</li>
            <li><b>macOS</b>: 메뉴바의 Pinstock 아이콘을 클릭하면 종목 리스트가 팝오버로 펼쳐집니다.</li>
        </ul>
        <p>보유 종목 시세는 5초마다, 미니 차트는 60초마다 자동 갱신됩니다.
        관심종목은 일봉 기준으로 60초마다 갱신돼요.
        (국내는 네이버 금융, 미국은 Yahoo Finance / 인터넷 연결 필요)</p>
        <p><b>창 다루기</b> — 관리·설정 창에는 제목 표시줄이 없습니다.
        <b>빈 곳을 끌어</b> 옮기고, <b>오른쪽 아래 모서리</b>로 크기를 바꿔요.
        닫을 때는 창 안의 <b>취소·닫기</b> 버튼이나 <b>Esc</b> 를 씁니다.</p>
        """,
    ),
    (
        "➕  종목 관리",
        "➕ 종목 추가 · 수정 · 삭제",
        """
        <p>트레이 아이콘 우클릭 → <b>종목 추가</b>(Windows 는 <b>📈 보유종목</b> 하위) 로
        다이얼로그를 엽니다.</p>
        <ul>
            <li><b>한국 주식</b>: <b>종목명</b> 으로 검색해 후보 드롭다운에서 선택하거나,
                6자리 종목 코드를 직접 입력
                (예: <code>삼성전자</code>, <code>카카오</code>, <code>005930</code>)</li>
            <li><b>미국 주식</b>: 시장 선택을 <i>미국</i> 으로 바꾸고
                <b>영문 티커 또는 종목명</b> 입력
                (예: <code>AAPL</code>, <code>Apple</code>, <code>Tesla</code>)</li>
            <li>평단가와 수량을 함께 입력하면 평가손익이 자동 계산됩니다.</li>
        </ul>

        <h3>💱 미국 주식 매수 기준 (환율)</h3>
        <p>미국 주식은 평단가를 <b>달러(USD)</b> 로 입력하고, 원화 손익 계산을 위해
        <b>매수 기준</b> 을 함께 고릅니다. 증권사마다 보유 화면에 보여주는 값이 다르기
        때문에(원화 단가가 아예 안 보이는 곳도 있음), <b>내 증권사 화면에 보이는 값</b>에
        맞춰 선택하면 됩니다. 무엇을 고르든 내부적으로는 <b>매수 환율</b> 하나로 환산해
        저장합니다.</p>
        <ul>
            <li><b>원화 매입단가</b> — 1주당 원화 매입가 (원/주)</li>
            <li><b>매수 환율</b> — 매수 당시 적용 환율 (원/$)</li>
            <li><b>원화 매입금액</b> — 원화 매입 총액 (원)</li>
            <li><b>모름</b> — 매수 환율 없이 <b>현재 환율</b> 로 계산합니다.
                주가 변동만 반영되고 환차손익은 제외돼요.</li>
        </ul>

        <p>수정·삭제는 위젯/팝오버의 종목 행을 <b>우클릭</b> 하면 메뉴가 뜹니다.</p>
        """,
    ),
    (
        "📋  일괄 편집",
        "📋 종목 관리 (일괄 편집)",
        """
        <p>트레이 메뉴 → <b>종목 관리</b>(Windows 는 <b>📈 보유종목</b> 하위) 에서
        모든 종목을 한 화면에서 정리할 수 있습니다.</p>
        <ul>
            <li><b>드래그</b> 로 종목 순서 변경</li>
            <li><b>표시 토글</b> 로 특정 종목을 숨김 처리 (데이터는 유지)</li>
            <li><b>왼쪽 체크박스</b> 로 여러 종목을 골라 <b>🗑 삭제</b> 로 한 번에 삭제
                (헤더 체크박스는 전체 선택). 두 개 이상 고르면 <b>추가·수정·정렬은
                잠깁니다</b> — 여러 종목에 걸치면 어디에 적용되는지 모호해서예요.</li>
            <li><b>종목명·수량·평가손익 헤더</b>를 클릭하면 정렬 (누를 때마다 내림차순 → 오름차순 → 정렬 없음). 정렬한 채 확인하면 그 순서로 저장됩니다.</li>
            <li><b>확인</b> 을 눌러야 변경사항이 저장됩니다.
                <b>취소</b> 면 원래대로 복원됩니다.</li>
        </ul>
        """,
    ),
    (
        "🏦  계좌",
        "🏦 여러 계좌로 나눠 관리하기",
        """
        <p>주계좌·연금·ISA 처럼 증권 계좌를 나눠서 종목을 관리할 수 있습니다.
        <b>같은 종목을 계좌마다 다른 평단가·수량으로</b> 따로 들고 있어도 각각 그대로
        표시돼요.</p>
        <p>계좌를 나눠 쓰지 않으면 계좌 관련 UI 는 <b>아무데도 나타나지 않습니다.</b>
        계좌를 하나 더 만드는 순간부터 보이기 시작해요.</p>

        <h3>📂 계좌 만들기 · 고치기</h3>
        <ul>
            <li><b>Windows</b>: 트레이 메뉴 → <b>📈 보유종목 → 🏦 계좌 관리</b></li>
            <li><b>macOS</b>: 팝오버 상단 <b>계좌 줄을 우클릭</b></li>
            <li>계좌마다 <b>이름(6자까지)</b> 과 <b>색</b> 을 정합니다. 이 색이 계좌 선택
                UI 와 종목 표시에 함께 쓰여요.</li>
            <li>▲▼ 로 계좌 순서를 바꿀 수 있습니다.</li>
        </ul>

        <h3>👁 계좌별로 보기</h3>
        <ul>
            <li><b>Windows</b>: 마스터 위젯의 <b>계좌</b> 드롭다운 ·
                <b>macOS</b>: 팝오버 상단 계좌 버튼</li>
            <li><b>전체</b> 또는 <b>계좌 하나</b>를 고릅니다. 여러 계좌를 동시에 켜는
                조합은 없어요 — 요약 숫자가 무엇의 합인지 흐려지기 때문입니다.</li>
            <li>계좌 필터와 <b>시장 필터(전체·한국·미국)</b> 는 함께 걸립니다.</li>
            <li><b>요약(총 매입금액·평가금액·평가손익·수익률)</b> 은 지금 화면에 보이는
                종목만 더한 값입니다.</li>
            <li><b>전체</b> 로 보는 중일 때, <b>Windows</b> 는 위젯 왼쪽에 계좌색 막대가 ·
                <b>macOS</b> 는 종목 행에 계좌 뱃지가 붙어 어느 계좌 것인지 구분됩니다.</li>
        </ul>

        <h3>↔️ 계좌 옮기기</h3>
        <p>종목의 계좌는 <b>수정 창</b>이나 <b>종목 관리 표의 계좌 칸</b>에서 바꿉니다.
        옮겨도 위젯 위치와 메모는 그대로 따라갑니다.</p>
        <p>옮긴 계좌에 <b>같은 종목이 이미 있으면</b> 두 보유분을 하나로 합칠지
        물어봅니다. 합치면 평단가는 수량 기준으로 다시 계산되고
        (예: 10주 70,000원 + 5주 60,000원 → 15주 66,667원), 되돌릴 수 없습니다.</p>

        <h3>🗑 계좌 지우기</h3>
        <p>종목이 남아 있는 계좌를 지우면 그 종목들을 어떻게 할지 물어봅니다 —
        <b>다른 계좌로 옮기기</b> 또는 <b>종목도 함께 삭제</b>. 계좌가 하나뿐일 때는
        지울 수 없어요 (종목을 둘 곳이 없어집니다).</p>

        <p>💡 <b>관심종목은 계좌를 타지 않습니다.</b> 어느 계좌를 보고 있든 하나의
        목록을 그대로 공유해요.</p>
        """,
    ),
    (
        "⭐  관심종목",
        "⭐ 관심종목 (보유와 별개로 지켜보기)",
        """
        <p>관심종목은 <b>보유 종목과 완전히 별개</b>인 워치리스트입니다. 평단가·수량·손익
        개념이 없고 <b>일봉 기준</b> 시세만 가볍게 따라갑니다. 같은 종목을 보유와 관심에
        동시에 둘 수도 있어요.</p>
        <ul>
            <li><b>지수 · 환율</b> — 추가 창에서 <b>'코스피'·'나스닥'</b> 같은 지수와
                <b>'달러'·'엔화'·'유로'·'위안'</b> 같은 환율도 검색해 넣을 수 있어요
                (원/달러 · 원/100엔 · 원/유로 · 원/위안). 관심종목에서만 쓸 수 있어요.</li>
            <li><b>진입</b> — <b>Windows</b>: 트레이(또는 마스터 위젯) 메뉴 →
                <b>⭐ 관심종목 → 추가 · 관리</b> ·
                <b>macOS</b>: 메뉴바 아이콘 우클릭/상단 앱 메뉴
                → <b>관심종목 추가 · 관심종목 관리</b></li>
            <li><b>Windows 전용</b>: <b>⭐ 관심종목 켜기/끄기</b>(최상위 메뉴 · 관심 위젯 전체 표시·숨김),
                <b>📐 화면 정렬 → 관심 위치 초기화</b>(흩어진 그룹 위치 정렬)</li>
        </ul>

        <h3>🗂 태그 그룹으로 펼쳐 보기</h3>
        <ul>
            <li><b>Windows</b>: 관심종목이 화면에 <b>태그별 그룹 위젯</b>으로 떠 있습니다.
                헤더(색 점 + 태그명 + 개수)를 <b>클릭</b>하면 펼쳐지고, <b>📌 고정</b>하면
                마우스가 벗어나도 펼친 상태가 유지됩니다.</li>
            <li><b>macOS</b>: 메뉴바 팝오버 안에서 <b>태그 그룹 아코디언</b>으로 표시됩니다.
                그룹 헤더(▸/▾)를 클릭하면 해당 태그의 종목들이 펼쳐지고 접힙니다.</li>
        </ul>

        <h3>🏷 태그 관리 · 필터</h3>
        <ul>
            <li>종목마다 태그를 <b>1개</b> 달 수 있고, 관리창의 <b>🏷 태그 관리</b> 에서
                태그 이름·색상을 추가·수정·삭제합니다.</li>
            <li><b>태그 필터</b>(관리창 상단)로 특정 태그의 종목만 골라 볼 수 있습니다.</li>
            <li><b>태그 삭제</b> 시 그 태그가 달린 종목을 <b>함께 삭제</b>할지
                <b>태그만 해제</b>(종목 유지)할지 물어봅니다.</li>
        </ul>

        <h3>📥 보유종목 동기화</h3>
        <ul>
            <li>관리창의 <b>📥 보유종목 동기화</b> 는 현재 보유 중인 종목 가운데
                <b>태그가 없는 것</b>을 <b>'보유중'</b> 태그로 관심종목에 한 번에 추가합니다.</li>
            <li>이미 다른 태그가 달린 종목은 그대로 둡니다(옮기지 않음).</li>
        </ul>

        <h3>🗑 여러 개 한 번에 정리</h3>
        <ul>
            <li>관리창에서 행 왼쪽 <b>체크박스</b>로 여러 종목을 고른 뒤 <b>🗑 삭제</b> 로 한꺼번에 삭제합니다.</li>
            <li><b>선택</b> 열 <b>헤더의 체크박스</b>로 (현재 필터에 보이는) 전체를 선택/해제합니다.</li>
            <li><b>표시 토글</b>로 특정 종목만 숨김(데이터 유지). <b>확인</b> 을 눌러야 저장됩니다.</li>
        </ul>

        <h3>📈 마우스 올리면 커지는 일봉 차트 (Windows · macOS)</h3>
        <ul>
            <li>관심종목 행의 미니 차트에 <b>마우스를 올리면</b> 일봉 차트가 크게 떠
                <b>5 · 20 · 60일 이동평균선</b>과 함께 보입니다.
                (이미 받아둔 캔들 재사용 — 추가 네트워크 호출 없음)</li>
            <li>관리창의 <b>기간</b> 드롭다운으로 일봉 스크롤 범위를 <b>3개월~5년</b> 중 고를 수 있습니다(기본 3개월).
                처음에는 최근 3개월이 보이고, 나머지는 드래그로 넘겨 봅니다. 주·월봉은 5년 전체를 넘겨 볼 수 있습니다.</li>
            <li>이동평균선 표시 여부는 관리창의 <b>확대 차트 이동평균선</b> 체크박스(5·20·60일)로 켜고 끕니다.</li>
            <li>관리창의 <b>확대 차트 보조축</b> 체크박스로 <b>날짜축</b>(아래에 대략적 월/일)과
                <b>가격축</b>(오른쪽에 최고가·평균가·최저가)을 각각 켜고 끌 수 있습니다.</li>
        </ul>
        """,
    ),
    (
        "📊  포트폴리오",
        "📊 포트폴리오 요약",
        """
        <p>마스터 위젯(Windows) / 팝오버 상단(macOS) 에서 전체 자산 현황을 확인할 수 있습니다.</p>
        <ul>
            <li><b>총 매입금액 · 평가금액 · 평가손익 · 수익률</b> 이 한눈에 표시됩니다.</li>
            <li>한국·미국 종목 합산이며, 미국 종목은 현재 환율로 원화 환산됩니다.</li>
        </ul>

        <h3>💱 미국 주식 수익률 기준 (원화 / 달러)</h3>
        <p>종목 상세를 펼치면 미국 주식의 <b>수익률(%)</b> 을 두 가지 기준으로 볼 수 있습니다.
        트레이(메뉴바) 메뉴의 <b>💱 미국 수익률 기준</b>(Windows 는 <b>⚙️ 설정</b> 하위) 으로
        전환하며, 설정은 저장됩니다.</p>
        <ul>
            <li><b>원화 기준</b> — 주가 변동과 환율 변동을 모두 반영한 수익률 (기본값)</li>
            <li><b>달러 기준</b> — 환율 영향을 뺀, 순수 주가 변동만의 수익률</li>
        </ul>
        <p>미국 주식 상세에는 <b>평가손익(주가분) · 환차손익 · 총손익</b> 이 각각 나뉘어 표시돼,
        손익이 주가에서 왔는지 환율에서 왔는지 한눈에 볼 수 있습니다.</p>

        <h3>🔤 미국 종목 표시 (이름 / 티커)</h3>
        <p>미국 종목을 <b>풀네임</b>(예: Apple Inc.) 대신 <b>티커</b>(예: AAPL) 로 보여줄 수 있습니다.
        트레이(메뉴바) 메뉴의 <b>🔤 미국 종목 표시</b>(Windows 는 <b>⚙️ 설정</b> 하위) 로 전환하며,
        보유종목·관심종목·차트에 함께 적용되고 설정은 저장됩니다. 지수·환율은 항상 이름으로 표시됩니다.</p>
        """,
    ),
    (
        "📈  차트",
        "📈 차트 보기",
        """
        <p>종목 옆 미니 차트로 시세 흐름을 빠르게 볼 수 있습니다.</p>
        <ul>
            <li><b>장중</b>: 당일 분봉 sparkline (실시간 흐름)</li>
            <li><b>장 외 시간 · 주말 · 공휴일</b>: 최근 30일 일봉 캔들 (자동 폴백)</li>
        </ul>
        <p>상승 시 빨강, 하락 시 파랑으로 표시됩니다 (한국식 색상).</p>
        """,
    ),
    (
        "📤  Excel 입출력",
        "📤 Excel 내보내기 · 📥 가져오기",
        """
        <p>트레이 메뉴(Windows 는 <b>⚙️ 설정</b> 하위)에서 종목 데이터를 Excel(.xlsx) 로 백업하거나
        다른 PC 로 옮길 수 있습니다.</p>
        <ul>
            <li><b>내보내기</b>: 현재 종목 전체를 Excel 파일로 저장</li>
            <li><b>가져오기</b>: Excel 파일에서 종목을 불러옴 (덮어쓰기 / 추가 모드 선택)</li>
        </ul>
        <p>컴퓨터를 바꾸거나 백업이 필요할 때 유용합니다.</p>

        <h3>🏦 계좌를 나눠 쓸 때</h3>
        <ul>
            <li><b>첫 번째 시트</b>는 전 계좌를 합친 목록입니다. 계좌 컬럼과 계좌별
                소계가 함께 들어가고, 하단에는 전체 요약이 붙습니다.</li>
            <li><b>두 번째 시트부터는 계좌마다 한 장</b>씩 — 그 계좌의 종목과 요약만
                담깁니다.</li>
            <li>가져올 때는 계좌 시트를 먼저 봅니다. 계좌 <b>이름·색·소속</b>이 그대로
                복원돼요.</li>
            <li>계좌 시트를 지우고 첫 시트만 남겨도, <b>계좌 컬럼</b>만 있으면 계좌를
                다시 만들어 배정합니다. 이 컬럼을 Excel 에서 직접 고쳐 종목을 다른
                계좌로 옮길 수도 있어요.</li>
            <li><b>병합</b>은 같은 계좌의 같은 종목끼리만 맞춰 갱신합니다. 다른 계좌에
                있는 같은 종목은 서로 건드리지 않아요.</li>
            <li><b>덮어쓰기</b>는 계좌 구성까지 Excel 의 것으로 교체합니다.</li>
        </ul>
        <p>계좌를 나눠 쓰지 않으면 시트는 한 장뿐이고 계좌 컬럼도 없습니다 — 계좌 기능
        이전에 만든 파일과 똑같은 모양이라 서로 그대로 주고받을 수 있어요.</p>
        """,
    ),
    (
        "📝  메모장",
        "📝 메모장 · 종목별 메모",
        """
        <h3>📝 메모장 (자유 메모)</h3>
        <p>투자와 관련된 내용을 자유롭게 적어두는 <b>메모장</b>입니다. 메모는 <b>1개</b>만
        있고, 적은 내용은 <b>자동으로 저장</b>됩니다.</p>
        <ul>
            <li><b>열기</b> — 트레이(메뉴바) 아이콘 우클릭 메뉴 → <b>📝 메모장</b>
                (Windows 는 마스터 위젯 우클릭 메뉴에서도 열 수 있어요).</li>
            <li><b>항상 위에 표시</b> — 위젯·팝오버를 보면서 옆에 띄워둘 수 있도록
                메모창은 항상 다른 창 위에 떠 있습니다.</li>
            <li><b>자동 저장</b> — 입력을 멈추면 잠시 뒤 자동 저장되고, 창을 닫을 때도
                저장됩니다. 앱을 껐다 켜도 내용이 그대로 유지돼요.</li>
        </ul>

        <h3>🗒 종목별 메모 (종목마다 따로)</h3>
        <p>전역 메모장과 별개로, <b>종목마다</b> 메모를 따로 남길 수 있습니다.</p>
        <ul>
            <li><b>작성</b> — 위젯·팝오버의 <b>종목 행을 우클릭 → 📝 메모</b>. 종목별로
                창이 따로 떠서 여러 종목 메모를 동시에 열어둘 수 있어요.</li>
            <li><b>모아보기</b> — 트레이(메뉴바) 메뉴 → <b>🗒 종목별 메모</b> 에서 메모를 남긴
                종목을 <b>카드 리스트</b>로 한눈에 봅니다. 카드를 클릭하면 그 종목 메모창이 열려요.</li>
            <li><b>자동 갱신</b> — 메모를 추가·수정하거나 종목을 삭제하면 모아보기 목록이
                바로 갱신됩니다. 메모창을 열면 입력칸에 바로 포커스가 가서 이어서 적을 수 있어요.</li>
        </ul>
        """,
    ),
    (
        "🔄  자동 업데이트",
        "🔄 자동 업데이트",
        """
        <p>새 버전이 나오면 업데이트 창에서 <b>다운로드·교체·재시작</b>이 한 번에 진행됩니다.</p>
        <ul>
            <li>앱을 켜면 <b>하루 한 번</b> 자동으로 새 버전을 확인합니다
                (시작 약 5초 뒤 · 같은 날 다시 켜도 재확인하지 않음).</li>
            <li>새 버전이 있으면 현재·최신 버전을 보여주는 <b>업데이트 창이 바로 뜹니다.</b></li>
            <li><b>이 버전에서는 업데이트를 하지 않음</b>을 선택하면 그 버전은
                자동 확인에서 다시 안내하지 않습니다 (수동 확인에서는 계속 보임).</li>
            <li>수동 확인은 <b>도움말</b> 의 <b>ℹ️ Pinstock 정보</b> 섹션 →
                <b>🔄 업데이트 확인</b> 에서 언제든 가능합니다.</li>
        </ul>
        """,
    ),
    (
        "🚀  자동 실행",
        "🚀 시작 시 자동 실행",
        """
        <p>PC를 켜거나 다시 시작했을 때 Pinstock 이 자동으로 뜨도록 설정할 수 있습니다.</p>
        <ul>
            <li>트레이(메뉴바) 메뉴 → <b>🚀 시작 시 자동 실행</b>(Windows 는 <b>⚙️ 설정</b> 하위) 을
                체크하면 켜집니다.</li>
            <li>다시 누르면 해제됩니다. 별도 관리자 권한은 필요 없습니다.</li>
            <li>Windows 는 현재 사용자 로그인 시, macOS 는 로그인 항목으로 실행됩니다.</li>
            <li>설치된 정식 빌드에서만 표시됩니다 (개발 모드 실행 시에는 숨겨짐).</li>
        </ul>
        """,
    ),
    (
        "🖱️  위젯 조작",
        "🖱️ 위젯 · 팝오버 조작법",
        """
        <h3>Windows 위젯</h3>
        <ul>
            <li><b>종목 위젯 좌클릭</b>: 평단가·수량·평가손익 등 상세 정보 펼치기
                (5초 후 자동 축소)</li>
            <li><b>종목 위젯 드래그</b>: 위젯을 원하는 위치로 이동</li>
            <li><b>여러 개를 한꺼번에 옮기기</b>: 트레이 →
                <b>📐 화면 정렬 → 🔲 위젯 묶어 옮기기</b> (아래 참고)</li>
            <li><b>종목 위젯 우클릭</b>: 차트 보기(관심종목과 같은 확대 일봉 차트) / 수정 / 삭제 메뉴</li>
            <li><b>마스터 위젯 우클릭</b>: 트레이 메뉴와 동일한 전체 메뉴
                (종목 추가·관리·Excel·정렬 등)</li>
            <li><b>트레이 아이콘 좌클릭</b>: 모든 위젯 표시 / 숨김 토글</li>
            <li><b>트레이 아이콘 우클릭</b>: 전체 메뉴 — 자주 쓰는 표시 토글은 최상위,
                추가·관리는 <b>📈 보유종목 · ⭐ 관심종목</b>, 정렬·Excel·자동 실행은
                <b>📐 화면 정렬 · ⚙️ 설정</b> 하위 메뉴로 묶여 있습니다.</li>
        </ul>
        <h3>🔲 위젯 묶어 옮기기 (Windows)</h3>
        <p>종목이 많아지면 위젯을 하나씩 끌어 옮기기가 번거롭습니다. 영역으로 여러 개를
        묶어 한꺼번에 옮길 수 있어요.</p>
        <ul>
            <li>트레이 → <b>📐 화면 정렬 → 🔲 위젯 묶어 옮기기</b> 를 고르면 커서가
                <b>십자</b>로 바뀝니다.</li>
            <li><b>드래그로 사각형을 그리면</b> 그 영역에 걸친 위젯들이 묶입니다
                (완전히 감싸지 않고 걸치기만 해도 잡혀요). 묶인 위젯은 테두리가
                강조색으로 바뀝니다.</li>
            <li>묶인 위젯 <b>아무거나 끌면</b> 나머지가 <b>서로 간격을 유지한 채</b>
                같이 움직입니다. 옮긴 위치는 바로 저장돼요.</li>
            <li>묶음은 <b>옮긴 뒤에도 유지</b>돼 여러 번 나눠서 위치를 다듬을 수 있습니다.</li>
        </ul>
        <p><b>묶음 해제</b> — 묶음 밖의 다른 위젯 클릭 · <b>Esc</b> · 메뉴 재실행.
        <b>위치 초기화</b>·<b>마스터 화면에 정렬</b>·필터 변경처럼 위젯이 자동으로
        재배치되는 동작에서는 알아서 풀립니다.</p>
        <p>💡 투명도가 <b>50% 이하</b>일 때는 위젯이 클릭을 통과시켜 옮길 수 없어,
        이 기능도 잠깁니다. 슬라이더를 올린 뒤 사용하세요.</p>

        <h3>macOS 팝오버</h3>
        <ul>
            <li><b>메뉴바 아이콘 좌클릭</b>: 팝오버 펼침 / 접기</li>
            <li><b>메뉴바 아이콘 우클릭</b>: 종목 추가·관리·Excel·도움말 등
                컨텍스트 메뉴</li>
            <li>화면 <b>상단 왼쪽 앱 메뉴바</b>(종목/파일/보기/도움말…) 에도
                같은 항목들이 있어요. 메뉴바 아이콘이 안 보일 때 백업 진입로로 활용하세요.</li>
            <li><b>팝오버의 종목 행 좌클릭</b>: 상세 정보 펼치기</li>
            <li><b>팝오버의 종목 행 우클릭</b>: 차트 보기 / 수정 / 삭제 메뉴</li>
            <li><b>팝오버 밖 클릭</b>: 자동으로 닫힘 (<b>📌 고정</b> 중이면 유지)</li>
        </ul>

        <h3>🪟 macOS 보유/관심 분리 (별도 창으로 떼어 보기)</h3>
        <ul>
            <li><b>탭 전환</b> — 팝오버 상단 <b>보유 / 관심</b> 탭으로 두 목록을 전환합니다.</li>
            <li><b>분리</b> — <b>보유</b> 또는 <b>관심</b> 탭을 <b>팝오버 밖으로 드래그</b>하면
                그 목록이 <b>독립 창</b>으로 떨어져 나옵니다. 보유 손익과 관심 시세를
                동시에 볼 수 있어요.</li>
            <li><b>합치기</b> — 분리된 창의 <b>⇤ 합치기</b> 버튼을 누르면 다시 팝오버로
                합쳐집니다. (그 버튼으로만 합쳐져요)</li>
            <li><b>창 이동</b> — 팝오버·분리 창 모두 <b>상단 탭 줄의 빈 공간</b>
                (보유는 요약 카드도 가능)을 잡고 끌어 옮깁니다.</li>
            <li><b>함께 토글</b> — 분리한 상태에서도 <b>메뉴바 아이콘 클릭</b>은 두 창을
                <b>함께</b> 표시/숨김합니다. 한 목록만 보고 싶으면 합쳐서 탭으로 보세요.</li>
            <li><b>창별 설정</b> — 분리 창도 <b>📌 고정 · 투명도 · 시장 필터(전체/한국/미국)
                · 위치</b>를 각각 따로 가집니다. <b>📌 고정</b>하면 다른 곳을 클릭해도
                그 창은 사라지지 않아요. 분리 상태와 창 위치는 저장돼 다음 실행에 복원됩니다.</li>
        </ul>
        """,
    ),
]


def _content_default_style() -> str:
    """QTextBrowser.document().setDefaultStyleSheet() 로 적용되어
    본문 HTML 의 색·간격을 다크 테마에 맞춘다."""
    return f"""
        body {{
            color: {C['text']};
            font-size: 14px;
            line-height: 1.6;
        }}
        h2 {{
            color: {C['blue']};
            font-size: 18px;
            margin-top: 0;
            margin-bottom: 10px;
        }}
        h3 {{
            color: {C['blue']};
            font-size: 15px;
            margin-top: 14px;
            margin-bottom: 6px;
        }}
        ul {{ margin-left: 16px; padding-left: 0; }}
        li {{ margin-bottom: 7px; }}
        code {{
            background: {C['bg2']};
            color: {C['blue']};
            padding: 2px 5px;
            border-radius: 4px;
            font-family: 'Consolas', 'Menlo', monospace;
        }}
    """


class HelpDialog(FramelessDialog):
    """좌측 카테고리 + 우측 본문의 단일 도움말 모달."""

    def __init__(self, parent=None, on_check_update=None):
        """
        on_check_update: 'Pinstock 정보' 섹션의 '🔄 업데이트 확인' 링크가 호출할
            콜백. None 이면 링크를 노출하지 않는다 — macOS 는 항상 manager 가
            전달하고, Windows 는 별도 '앱 정보' 메뉴에서 업데이트를 확인하므로
            도움말에서는 생략한다.
        """
        super().__init__(parent)
        self._on_check_update = on_check_update
        self.setWindowTitle("Pinstock 도움말")
        self.resize(780, 560)
        self.setStyleSheet(DIALOG_STYLE + FRAMELESS_CARD_STYLE)
        # 정적 카테고리 + 런타임에 만드는 'Pinstock 정보'(버전·업데이트 확인 노출
        # 여부가 가변) 섹션. 마지막에 붙여 '시작하기' 가 기본 선택으로 남게 한다.
        self._sections = list(HELP_SECTIONS) + [self._about_section()]
        self._build_ui()

    def _about_section(self) -> tuple[str, str, str]:
        """버전 · 업데이트 확인 · 라이선스를 담은 'Pinstock 정보' 섹션.

        예전 About 다이얼로그를 도움말 안으로 흡수한 것. 업데이트 확인은
        on_check_update 가 있을 때만 링크로 노출되며, 클릭은 QTextBrowser 의
        anchorClicked 로 받아 콜백을 호출한다 (_on_anchor_clicked 참고)."""
        deps_html = "\n".join(
            f'<li><b>{name}</b> — {license_name} '
            f'<a href="{url}">홈페이지</a></li>'
            for name, license_name, url in _DEPENDENCIES
        )
        update_html = ""
        if self._on_check_update is not None:
            update_html = (
                '<p><a href="pinstock:check-update">🔄 업데이트 확인</a> — '
                '최신 버전이 있는지 지금 확인합니다.</p>'
            )
        body = f"""
        <p><b>Pinstock</b> · 버전 {__version__}<br>
        한국·미국 주식 미니 위젯</p>
        {update_html}
        <h3>라이선스</h3>
        <p><b>Pinstock</b> — {_APP_LICENSE_LINE}</p>
        <p><b>사용 중인 오픈소스 라이브러리</b></p>
        <ul>
            {deps_html}
        </ul>
        """
        return ("ℹ️  Pinstock 정보", "ℹ️ Pinstock 정보", body)

    def _on_anchor_clicked(self, url):
        """본문 링크 분기. '업데이트 확인'은 콜백으로, 라이브러리 홈페이지 등
        외부 링크는 기본 브라우저로 보낸다. content_view 는 setOpenLinks(False)
        라 자동 내비게이션이 없고 모든 클릭이 여기로 들어온다."""
        if url.scheme() == "pinstock":
            if self._on_check_update is not None:
                self._on_check_update()
            return
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def _build_ui(self):
        root = QVBoxLayout(self.card)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(10)

        # 좌측: 카테고리 리스트 — 짧은 라벨로 통일해 컴팩트하게.
        # 가로 스크롤은 사이드바 UX 에 어울리지 않으므로 끄고, 라벨이
        # 길어질 경우엔 ellipsis(…) 로 잘려 표시되도록 한다.
        self.category_list = QListWidget()
        self.category_list.setFixedWidth(200)
        self.category_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.category_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.category_list.setHorizontalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self.category_list.setStyleSheet(self._list_style())
        for sidebar_label, _h2, _body in self._sections:
            QListWidgetItem(sidebar_label, self.category_list)

        # 우측: 본문 — 자동 링크 내비게이션을 끄고(setOpenLinks(False))
        # anchorClicked 로 직접 분기한다. '업데이트 확인'(내부 동작)과 외부
        # 홈페이지 링크를 한 핸들러에서 갈라 처리하기 위함.
        self.content_view = QTextBrowser()
        self.content_view.setOpenLinks(False)
        self.content_view.anchorClicked.connect(self._on_anchor_clicked)
        self.content_view.document().setDefaultStyleSheet(_content_default_style())
        self.content_view.setStyleSheet(
            f"QTextBrowser {{ background: {C['bg2']}; color: {C['text']}; "
            f"border: 1px solid {C['border']}; border-radius: 8px; padding: 14px; }}"
        )

        body_row = QHBoxLayout()
        body_row.setSpacing(10)
        body_row.addWidget(self.category_list)
        body_row.addWidget(self.content_view, 1)
        root.addLayout(body_row, 1)

        # 하단 닫기 버튼
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.btn_close = QPushButton("닫기")
        self.btn_close.setProperty("flat", "true")
        self.btn_close.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_close)
        root.addLayout(btn_row)

        # 시그널 + 초기 선택
        self.category_list.currentRowChanged.connect(self._show_section)
        self.category_list.setCurrentRow(0)

    def _show_section(self, row: int):
        if not (0 <= row < len(self._sections)):
            return
        _sidebar, body_title, body_html = self._sections[row]
        html = f"<h2>{body_title}</h2>\n{body_html}"
        self.content_view.setHtml(html)
        self.content_view.verticalScrollBar().setValue(0)

    def _list_style(self) -> str:
        return f"""
            QListWidget {{
                background: {C['bg2']};
                color: {C['text']};
                border: 1px solid {C['border']};
                border-radius: 8px;
                padding: 4px;
                font-size: 13px;
                outline: 0;
            }}
            QListWidget::item {{
                padding: 8px 10px;
                border-radius: 5px;
            }}
            QListWidget::item:hover {{ background: {C['surface']}; }}
            QListWidget::item:selected {{
                background: {C['blue']};
                color: {C['bg']};
                font-weight: bold;
            }}
        """
