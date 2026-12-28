"""FOLSOM Customer Profile 回归测试。"""

from __future__ import annotations

import subprocess
import sys
import zipfile
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
from ro_generator.generator import (
    export_invoice_group_from_snapshot,
    generate,
    preview,
    preview_invoice_group_from_snapshot,
)
from ro_generator.models import DocumentRequest
from ro_generator.profiles import (
    GenerationContext,
    create_folsom_profile,
    profile_scope,
)
from ro_generator.template_mapping import load_template_mapping
from ro_generator.workbook_snapshot import build_workbook_snapshot


@pytest.fixture(scope="module")
def folsom_base(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("folsom") / "synthetic_folsom.xlsx"
    script = Path(__file__).resolve().parents[3] / "tests/fixtures/generate_folsom_base.py"
    subprocess.run([sys.executable, str(script), str(target)], check=True)
    return target


@pytest.fixture(scope="module")
def folsom_context(folsom_base: Path) -> GenerationContext:
    return GenerationContext(profile=create_folsom_profile(), base_file=folsom_base)


def test_folsom_profile_loads_all_25_mappings() -> None:
    profile = create_folsom_profile()
    assert profile.profile_id == "folsom"
    assert profile.capabilities.sellers == ("ALL LINK", "EMAX PTE", "STAR EVERLAST", "GS OD")
    mapping_paths = sorted(profile.assets.mapping_root.glob("*/mappings/*.yaml"))
    assert len(mapping_paths) == 25
    with profile_scope(profile):
        for path in mapping_paths:
            mapping = load_template_mapping(path)
            assert mapping.template_path.exists()


def test_folsom_all_link_pi_dynamic_address_and_db_pricing(
    folsom_context: GenerationContext,
    folsom_base: Path,
) -> None:
    # 1. F 开头 -> FOLSOM OF FLORIDA，且 PI 单价取 DATA BASE R列 (72.60 / 49.50)
    res_f = preview(
        DocumentRequest(
            base_file=str(folsom_base),
            po_no="F1126SYN01",
            documents=("PI",),
            seller="ALL LINK",
        ),
        context=folsom_context,
    )
    assert res_f.status == "success"
    assert res_f.warnings == ()
    assert res_f.preview is not None
    assert res_f.preview.resolved_values["bill_to"] == "FOLSOM OF FLORIDA"
    assert res_f.preview.resolved_values["ship_to_line3"] == "ODESSA, FL 33556"
    assert res_f.preview.resolved_values["document_date"] == "2026-07-01"
    assert res_f.preview.lines[0]["unit_price"] == "$72.60"
    assert res_f.preview.lines[0]["description"] == "SYN REEL 5000 CLIENT DESC"

    # 2. TF 开头 -> 与 F 开头逻辑一致 (FOLSOM OF FLORIDA)
    res_tf = preview(
        DocumentRequest(
            base_file=str(folsom_base),
            po_no="TF1215SYN03",
            documents=("PI",),
            seller="ALL LINK",
        ),
        context=folsom_context,
    )
    assert res_tf.status == "success"
    assert res_tf.preview is not None
    assert res_tf.preview.resolved_values["bill_to"] == "FOLSOM OF FLORIDA"
    assert res_tf.preview.resolved_values["ship_to_line2"] == "1920 GUNN HIGHWAY"

    # 3. M 开头 -> FOLSOM CORP (NJ)，且 PO RECORD ORDER DATE 为空时不回退 NEW PO Issue Date
    res_m = preview(
        DocumentRequest(
            base_file=str(folsom_base),
            po_no="M-0127SYN02",
            documents=("PI",),
            seller="ALL LINK",
        ),
        context=folsom_context,
    )
    assert res_m.status == "success"
    assert res_m.preview is not None
    assert res_m.preview.resolved_values["bill_to"] == "FOLSOM CORP"
    assert res_m.preview.resolved_values["ship_to_line3"] == "Mahwah, NJ 07430"
    assert res_m.preview.resolved_values.get("document_date", "") == ""


def test_folsom_multi_variant_po_and_pi(
    folsom_context: GenerationContext,
    folsom_base: Path,
    tmp_path: Path,
) -> None:
    # ALL LINK PO -> 2 变体 (EMAX 货物流内部 DB O列=28.50, STAR EVERLAST DB K列=7.50)
    po_preview = preview(
        DocumentRequest(
            base_file=str(folsom_base),
            po_no="F1126SYN01",
            documents=("PO",),
            seller="ALL LINK",
        ),
        context=folsom_context,
    )
    assert po_preview.status == "success"
    assert len(po_preview.previews) == 2
    assert po_preview.previews[0].lines[0]["unit_price"] == "$28.50"
    assert po_preview.previews[1].lines[0]["unit_price"] == "$7.50"

    # STAR EVERLAST PI -> 2 变体 (ALL LINK A套 7.50, EMAX 28.50)
    se_pi = preview(
        DocumentRequest(
            base_file=str(folsom_base),
            po_no="F1126SYN01",
            documents=("PI",),
            seller="STAR EVERLAST",
        ),
        context=folsom_context,
    )
    assert se_pi.status == "success"
    assert len(se_pi.previews) == 2
    assert se_pi.previews[0].lines[0]["unit_price"] == "$7.50"
    assert se_pi.previews[1].lines[0]["unit_price"] == "$28.50"

    # 导出 ALL LINK PO 自动打 ZIP，包含两份 xlsx
    export_res = generate(
        DocumentRequest(
            base_file=str(folsom_base),
            po_no="F1126SYN01",
            documents=("PO",),
            seller="ALL LINK",
            output_dir=str(tmp_path),
        ),
        context=folsom_context,
    )
    assert export_res.status == "success"
    assert export_res.output_file is not None
    assert export_res.output_file.endswith(".zip")
    with zipfile.ZipFile(export_res.output_file) as zf:
        assert len(zf.namelist()) == 2


def test_folsom_invoice_group_variants_and_independent_pl_cartons(
    folsom_context: GenerationContext,
    folsom_base: Path,
    tmp_path: Path,
) -> None:
    snapshot = build_workbook_snapshot(str(folsom_base), context=folsom_context)
    group = next(
        item for item in snapshot.invoice_summary if item.display_invoice_no == "2301-202607160001"
    )
    assert set(group.sellers) == {"ALL LINK", "EMAX PTE", "STAR EVERLAST", "GS OD"}

    # 1. EMAX PTE INVOICE 预览 -> 4 变体，单价取 PO RECORD (P=62.50, S=28.00, T=34.50, U=7.50)
    # 且品名严格按模板规则取 PR G列 (SYN REEL 5000)，不取 H列 TOOLING COST
    emax_inv = preview_invoice_group_from_snapshot(
        snapshot,
        group.invoice_group_key,
        seller="EMAX PTE",
        document="INVOICE",
        context=folsom_context,
    )
    assert emax_inv.status == "success"
    assert len(emax_inv.previews) == 4
    assert [p.lines[0]["unit_price"] for p in emax_inv.previews] == [
        "$62.50",
        "$28.00",
        "$34.50",
        "$7.50",
    ]
    assert all(p.lines[0]["description"] == "SYN REEL 5000" for p in emax_inv.previews)

    # 2. STAR EVERLAST INVOICE 预览 -> 3 变体 (A套 7.50, B套 7.50, EMAX 28.00)，品名均为 PR G列
    se_inv = preview_invoice_group_from_snapshot(
        snapshot,
        group.invoice_group_key,
        seller="STAR EVERLAST",
        document="INVOICE",
        context=folsom_context,
    )
    assert se_inv.status == "success"
    assert len(se_inv.previews) == 3
    assert [p.lines[0]["unit_price"] for p in se_inv.previews] == ["$7.50", "$7.50", "$28.00"]
    assert all(p.lines[0]["description"] == "SYN REEL 5000" for p in se_inv.previews)

    # 3. ALL LINK PL 预览 -> FOLSOM 独立装箱与箱号规则：
    # Line 1: qty=200, Master carton=12 -> CTNS=17, Fr=1, To=17
    # Line 2: qty=160, Master carton=12 -> CTNS=14, Fr=1, To=14 (独立不累计!)
    al_pl = preview_invoice_group_from_snapshot(
        snapshot,
        group.invoice_group_key,
        seller="ALL LINK",
        document="PL",
        context=folsom_context,
    )
    assert al_pl.status == "success"
    assert al_pl.warnings == ()
    assert al_pl.preview is not None
    assert al_pl.preview.resolved_values["ship_to"] == "FOLSOM OF FLORIDA"
    l1, l2 = al_pl.preview.lines[0], al_pl.preview.lines[1]
    assert (l1["carton_from"], l1["carton_to"], l1["carton_count"]) == (1, 17, "17")
    assert (l2["carton_from"], l2["carton_to"], l2["carton_count"]) == (1, 14, "14")
    assert Decimal(str(l1["net_weight"])) == Decimal("144.50")  # 17 * 8.50
    assert Decimal(str(l1["gross_weight"])) == Decimal("170.00")  # 17 * 10.00

    # 4. EMAX PTE 同时导出 INVOICE + PL -> 4 份工作簿打 ZIP（2 份双 Sheet + 2 份模具单 Sheet）
    emax_export = export_invoice_group_from_snapshot(
        snapshot,
        group.invoice_group_key,
        seller="EMAX PTE",
        documents=("INVOICE", "PL"),
        output_dir=str(tmp_path / "emax_inv_pl"),
        context=folsom_context,
    )
    assert emax_export.status == "success"
    assert emax_export.output_file is not None
    assert len(emax_export.files) == 4
    with zipfile.ZipFile(emax_export.output_file) as zf:
        names = sorted(zf.namelist())
        assert len(names) == 4
        for name in names:
            extracted = tmp_path / "check" / name
            extracted.parent.mkdir(parents=True, exist_ok=True)
            extracted.write_bytes(zf.read(name))
            wb = openpyxl.load_workbook(extracted, data_only=False)
            if "TOOLING" in name:
                assert wb.sheetnames == ["INVOICE"]
            else:
                assert set(wb.sheetnames) == {"INVOICE", "Packing List"}
            wb.close()


def test_folsom_shipment_quantity_supports_cross_month_single_column() -> None:
    profile = create_folsom_profile()
    rules = profile.rules
    schema = profile.schema

    # 1. 跨月：INVOICE# 为 202607，实际出货填在唯一非空列 202611
    val, col = rules.shipment_quantity_for_row(
        {"INVOICE#": "2301-202607160001", "202607": None, "202611": 200},
        schema,
    )
    assert (val, col) == (200, "202611")

    # 2. 多月非空：按 INVOICE# 中的 YYYYMM 精确命中
    val, col = rules.shipment_quantity_for_row(
        {"INVOICE#": "2301-202611160001", "202607": 100, "202611": 200},
        schema,
    )
    assert (val, col) == (200, "202611")

    # 3. 多月非空但 INVOICE# 年月未命中：不猜测，返回 None
    val, col = rules.shipment_quantity_for_row(
        {"INVOICE#": "2301-202609160001", "202607": 100, "202611": 200},
        schema,
    )
    assert (val, col) == (None, "202609")

    # 4. 全部月份列为空或 0：返回 None
    val, col = rules.shipment_quantity_for_row(
        {"INVOICE#": "2301-202607160001", "202607": 0, "202611": None},
        schema,
    )
    assert (val, col) == (None, "202607")
