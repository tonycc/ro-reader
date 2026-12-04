"""生成 FOLSOM 合成测试工作簿（不含任何真实业务文件）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from openpyxl import Workbook

DEFAULT_OUTPUT = Path(__file__).parent / "synthetic_folsom.xlsx"

DATA_BASE_HEADERS = [
    "Model #",
    "REEL DESCRIPTION",
    "EP开给ALL LINK发票 模具品名",
    "星耀恒开给ALL LINK佣金品名（B套做账用）",
    "GS MODEL",
    "Category",
    "MOQ",
    "FOB LT",
    "原Reel FOB",
    "户外报关价格",
    "星耀恒开给ALL LINK价格（A套收款用）",
    "星耀恒开给ALL LINK佣金价格（B套做账用）",
    "星耀恒开给EP价格",
    "Emax PTE开给ALL LINK 模具费用",
    "Emax PTE开给ALL LINK 货物流发票-内部使用",
    "Emax PTE开给ALL LINK 模具费用-内部使用",
    "Emax PTE开给星耀恒价格",
    "ALL LINK开给FOLSOM LDP",
    "inner case value",
    "Master carton",
    "N/W",
    "G/W",
    "L",
    "W",
    "H",
    "CBM",
    "包装",
    "UPC",
    "RFID",
    "BRAND",
    "主件编号",
]

PO_RECORD_HEADERS = [
    "仓库",
    "ORDER DATE",
    "PI#",
    "PO#",
    "QTY",
    "Model #",
    "REEL DESCRIPTION",
    "EP开给ALL LINK发票 模具品名",
    "星耀恒开给ALL LINK佣金品名（B套做账用）",
    "FOB",
    "updated FOB",
    "户外报关价格/向星耀恒请款价格",
    "星耀恒开给ALL LINK价格（A套收款用）",
    "星耀恒开给ALL LINK佣金价格（B套做账用）",
    "星耀恒开给EP价格",
    "Emax PTE开给ALL LINK 模具费用",
    "运费和FET COST",
    "AMOUNT",
    "Emax PTE开给ALL LINK 货物流发票-内部使用",
    "Emax PTE开给ALL LINK 模具费用-内部使用",
    "Emax PTE开给星耀恒价格",
    "ALL LINK开给FOLSOM LDP",
    "AMOUNT2",
    "PI DATE",
    "INVOICE#",
    "ETD",
    "ETA",
    "202601",
    "202602",
    "202603",
    "202604",
    "202605",
    "202606",
    "202607",
    "202608",
    "202609",
    "202610",
    "202611",
    "202612",
    "BALANCE",
    "体积",
]

NEW_PO_HEADERS = [
    "                                              PO#",
    "QTY",
    "Model #",
    "UPC",
    "Description",
    "LDP",
    "EXT $",
    "CASE PACK",
    "MASTER PACK",
    "MOQ",
    "PO Issue date",
]


def generate_folsom_base(output_path: Path = DEFAULT_OUTPUT) -> Path:
    wb = Workbook()

    # 1. PO RECORD (header row 3, data row 4)
    ws_pr = wb.active
    assert ws_pr is not None
    ws_pr.title = "PO RECORD"
    ws_pr.append(["", "", "", "", "", "", "", "", "", "", "", "发票1、2"])
    ws_pr.append(["", "", "", "", "", "", "", "", "", "", "", "FOB*50%"])
    ws_pr.append(PO_RECORD_HEADERS)

    # Row 4: FL warehouse (F prefix), with ORDER DATE, shipped in 202607 (matching INVOICE#)
    ws_pr.append(
        [
            "ODESSA,FL",
            date(2026, 7, 1),
            "2301-202607160001",
            "F1126SYN01",
            200,
            "SYN5000",
            "SYN REEL 5000",
            "SYN REEL 5000 TOOLING COST",
            "SYN REEL 5000 COMMISSION FEE",
            52.00,
            54.00,
            27.00,  # L: GS OD
            7.50,  # M: SE -> AL A
            7.50,  # N: SE -> AL B
            28.00,  # O: SE -> EP
            62.50,  # P: EP tooling
            None,
            12500.00,
            28.00,  # S: EP internal
            34.50,  # T: EP tooling internal
            7.50,  # U: EP -> SE
            72.00,  # V: AL -> FOLSOM LDP
            14400.00,
            date(2026, 10, 15),
            "2301-202607160001",
            date(2026, 10, 20),
            date(2026, 11, 20),
            None,
            None,
            None,
            None,
            None,
            None,
            200,  # 202607
            None,
            None,
            None,
            None,
            None,
            0,
            0.90,
        ]
    )
    # Row 5: Second line in same FL PO & invoice
    ws_pr.append(
        [
            "ODESSA,FL",
            date(2026, 7, 1),
            "2301-202607160001",
            "F1126SYN01",
            160,
            "SYN4000",
            "SYN REEL 4000",
            "SYN REEL 4000 TOOLING COST",
            "SYN REEL 4000 COMMISSION FEE",
            38.00,
            38.00,
            19.00,
            7.50,
            7.50,
            20.00,
            40.00,
            None,
            6400.00,
            20.00,
            20.00,
            7.50,
            49.00,
            7840.00,
            date(2026, 10, 15),
            "2301-202607160001",
            date(2026, 10, 20),
            date(2026, 11, 20),
            None,
            None,
            None,
            None,
            None,
            None,
            160,  # 202607
            None,
            None,
            None,
            None,
            None,
            0,
            0.50,
        ]
    )
    # Row 6: NJ warehouse (M prefix), ORDER DATE intentionally blank (must NOT fallback to NEW PO)
    ws_pr.append(
        [
            "MAWAH,NJ",
            None,
            "2301-202608240001",
            "M-0127SYN02",
            108,
            "SYN4000",
            "SYN REEL 4000",
            "SYN REEL 4000 TOOLING COST",
            "SYN REEL 4000 COMMISSION FEE",
            38.00,
            38.00,
            19.00,
            7.50,
            7.50,
            20.00,
            40.00,
            None,
            4320.00,
            20.00,
            20.00,
            7.50,
            49.00,
            5292.00,
            date(2026, 12, 15),
            "2301-202608240001",
            date(2026, 12, 20),
            date(2027, 1, 20),
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            108,  # 202608
            None,
            None,
            None,
            None,
            0,
            0.50,
        ]
    )
    # Row 7: TF prefix -> same FL address rule as F prefix
    ws_pr.append(
        [
            "ODESSA,FL",
            date(2026, 9, 10),
            "2301-202609100001",
            "TF1215SYN03",
            120,
            "SYN5000",
            "SYN REEL 5000",
            "SYN REEL 5000 TOOLING COST",
            "SYN REEL 5000 COMMISSION FEE",
            52.00,
            54.00,
            27.00,
            7.50,
            7.50,
            28.00,
            62.50,
            None,
            7500.00,
            28.00,
            34.50,
            7.50,
            72.00,
            8640.00,
            date(2027, 1, 15),
            "2301-202609100001",
            date(2027, 1, 20),
            date(2027, 2, 20),
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            120,  # 202609
            None,
            None,
            None,
            0,
            0.60,
        ]
    )

    # 2. DATA BASE (header row 3, data row 4; intentionally distinct PI/PO prices vs PO RECORD)
    ws_db = wb.create_sheet("DATA BASE")
    ws_db.append(["", "", "", "", "", "", "", "", "", "发票1、2"])
    ws_db.append(["", "", "", "", "", "", "", "", "", "FOB*50%"])
    ws_db.append(DATA_BASE_HEADERS)
    ws_db.append(
        [
            "SYN5000",
            "SYN REEL 5000",
            "SYN REEL 5000 TOOLING COST",
            "SYN REEL 5000 COMMISSION FEE",
            "GS-5000",
            "Single reel",
            156,
            120,
            55.00,
            27.50,  # J: GS OD (differs from PR 27.00 to verify PI/PO uses DB)
            7.50,  # K: SE -> AL A
            7.50,  # L: SE -> AL B
            28.50,  # M: SE -> EP
            63.00,  # N: EP tooling
            28.50,  # O: EP internal
            34.50,  # P: EP tooling internal
            7.50,  # Q: EP -> SE
            72.60,  # R: AL -> FOLSOM LDP
            2,
            12,  # Master carton -> ceil(200/12)=17
            8.50,  # N/W per carton
            10.00,  # G/W per carton
            40,
            30,
            25,
            0.0528,  # CBM per carton
            "carton",
            "799967000001",
            None,
            "SYN",
            None,
        ]
    )
    ws_db.append(
        [
            "SYN4000",
            "SYN REEL 4000",
            "SYN REEL 4000 TOOLING COST",
            "SYN REEL 4000 COMMISSION FEE",
            "GS-4000",
            "Single reel",
            156,
            90,
            38.00,
            19.00,
            7.50,
            7.50,
            20.00,
            40.50,
            20.00,
            20.50,
            7.50,
            49.50,
            2,
            12,  # Master carton -> ceil(160/12)=14
            6.00,
            7.20,
            35,
            28,
            22,
            0.0357,
            "carton",
            "799967000002",
            None,
            "SYN",
            None,
        ]
    )

    # 3. NEW PO (header row 1, data row 2)
    ws_np = wb.create_sheet("NEW PO")
    ws_np.append(NEW_PO_HEADERS)
    ws_np.append(
        [
            "F1126SYN01",
            200,
            "SYN5000",
            "799967000001",
            "SYN REEL 5000 CLIENT DESC",
            72.60,
            14520.00,
            2,
            12,
            156,
            date(2026, 6, 15),
        ]
    )
    ws_np.append(
        [
            "F1126SYN01",
            160,
            "SYN4000",
            "799967000002",
            "SYN REEL 4000 CLIENT DESC",
            49.50,
            7920.00,
            2,
            12,
            156,
            date(2026, 6, 15),
        ]
    )
    ws_np.append(
        [
            "M-0127SYN02",
            108,
            "SYN4000",
            "799967000002",
            "SYN REEL 4000 NJ DESC",
            49.50,
            5346.00,
            2,
            12,
            156,
            date(2026, 8, 1),
        ]
    )
    ws_np.append(
        [
            "TF1215SYN03",
            120,
            "SYN5000",
            "799967000001",
            "SYN REEL 5000 TF DESC",
            72.60,
            8712.00,
            2,
            12,
            156,
            date(2026, 9, 1),
        ]
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)
    return output_path


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUTPUT
    path = generate_folsom_base(target)
    print(f"Generated FOLSOM synthetic fixture: {path}")
