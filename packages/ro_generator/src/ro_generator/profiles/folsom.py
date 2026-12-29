"""FOLSOM：多主体 LDP 贸易链路、6 位年月出货、动态双仓库地址与每行独立箱号。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, Decimal
from types import MappingProxyType

from ro_generator.base_schema import BaseSchema, load_base_schema
from ro_generator.errors import InvalidProfileError
from ro_generator.models import OrderLine
from ro_generator.profiles.base import (
    CustomerProfile,
    DocumentVariant,
    ProfileAssets,
    ProfileCapabilities,
)
from ro_generator.profiles.manifest import (
    load_profile_assets,
    load_profile_manifest,
    manifest_string,
)
from ro_generator.profiles.ro import RoRules
from ro_generator.resources import profile_root

_FOLSOM_NJ_ADDRESS = (
    "FOLSOM CORP",
    "43 McKee Dr",
    "Mahwah, NJ 07430",
    "201-529-3550",
)
_FOLSOM_FL_ADDRESS = (
    "FOLSOM OF FLORIDA",
    "1920 GUNN HIGHWAY",
    "ODESSA, FL 33556",
    "813-926-3582",
)


@dataclass(frozen=True)
class FolsomRules(RoRules):
    profile_id: str = "folsom"
    seller_to_buyer: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType(
            {
                "ALL LINK": "FOLSOM",
                "EMAX PTE": "ALL LINK",
                "EMAX PTE_TOOLING": "ALL LINK",
                "EMAX PTE_TOOLING_INTERNAL": "ALL LINK",
                "EMAX PTE_STAR_EVERLAST": "STAR EVERLAST",
                "STAR EVERLAST": "ALL LINK",
                "STAR EVERLAST_B": "ALL LINK",
                "STAR EVERLAST_EMAX": "EMAX PTE",
                "GS OD": "STAR EVERLAST",
            }
        )
    )
    quantity_source_by_document: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType(
            {
                "PI": "customer_po.order_quantity",
                "PO": "customer_po.order_quantity",
                "INVOICE": "po_record.invoice_month_quantity",
                "PL": "po_record.invoice_month_quantity",
            }
        )
    )
    rule_modules: tuple[str, ...] = (
        "ro_generator.profiles.folsom",
        "ro_generator.line_rules",
        "ro_generator.header_rules",
        "ro_generator.totals_rules",
        "ro_generator.packager",
    )
    include_customer_po_only_orders: bool = True
    per_line_carton_numbering: bool = True

    def category_for_value(self, value: object) -> int | None:
        if isinstance(value, str):
            aliases = {"combo": 1, "rod": 2, "single rod": 2, "reel": 3, "single reel": 3}
            category = aliases.get(" ".join(value.strip().casefold().split()))
            if category is not None:
                return category
        return super().category_for_value(value)

    def document_variants(
        self, document_type: str, seller: str, lines: tuple[OrderLine, ...]
    ) -> tuple[DocumentVariant, ...]:
        _ = lines
        variants_map: dict[tuple[str, str], tuple[DocumentVariant, ...]] = {
            ("PO", "ALL LINK"): (
                DocumentVariant(
                    "EMAX_INTERNAL",
                    "PURCHASE ORDER · EMAX PTE（货物流内部）",
                    "PO_EMAX_INTERNAL",
                    "EMAX PTE",
                ),
                DocumentVariant(
                    "STAR_EVERLAST",
                    "PURCHASE ORDER · STAR EVERLAST",
                    "PO_STAR_EVERLAST",
                    "STAR EVERLAST",
                ),
            ),
            ("INVOICE", "EMAX PTE"): (
                DocumentVariant(
                    "TOOLING",
                    "INVOICE · 模具费用（收款用）",
                    "INVOICE_TOOLING",
                    "EMAX PTE_TOOLING",
                ),
                DocumentVariant(
                    "INTERNAL",
                    "INVOICE · 货物流内部",
                    "INVOICE_INTERNAL",
                    "EMAX PTE",
                ),
                DocumentVariant(
                    "TOOLING_INTERNAL",
                    "INVOICE · 模具费用（内部）",
                    "INVOICE_TOOLING_INTERNAL",
                    "EMAX PTE_TOOLING_INTERNAL",
                ),
                DocumentVariant(
                    "STAR_EVERLAST",
                    "INVOICE · STAR EVERLAST",
                    "INVOICE_STAR_EVERLAST",
                    "EMAX PTE_STAR_EVERLAST",
                ),
            ),
            ("PL", "EMAX PTE"): (
                DocumentVariant(
                    "INTERNAL",
                    "PACKING LIST · 货物流内部",
                    "PL_INTERNAL",
                    "EMAX PTE",
                ),
                DocumentVariant(
                    "STAR_EVERLAST",
                    "PACKING LIST · STAR EVERLAST",
                    "PL_STAR_EVERLAST",
                    "EMAX PTE_STAR_EVERLAST",
                ),
            ),
            ("PI", "STAR EVERLAST"): (
                DocumentVariant(
                    "ALL_LINK",
                    "PROFORMA INVOICE · ALL LINK（A套）",
                    "PI_ALL_LINK",
                    "STAR EVERLAST",
                ),
                DocumentVariant(
                    "EMAX",
                    "PROFORMA INVOICE · EMAX PTE",
                    "PI_EMAX",
                    "STAR EVERLAST_EMAX",
                ),
            ),
            ("INVOICE", "STAR EVERLAST"): (
                DocumentVariant(
                    "ALL_LINK_A",
                    "INVOICE · ALL LINK（A套收款用）",
                    "INVOICE_ALL_LINK_A",
                    "STAR EVERLAST",
                ),
                DocumentVariant(
                    "ALL_LINK_B",
                    "INVOICE · ALL LINK（B套做账用）",
                    "INVOICE_ALL_LINK_B",
                    "STAR EVERLAST_B",
                ),
                DocumentVariant(
                    "EMAX",
                    "INVOICE · EMAX PTE",
                    "INVOICE_EMAX",
                    "STAR EVERLAST_EMAX",
                ),
            ),
            ("PL", "STAR EVERLAST"): (
                DocumentVariant(
                    "ALL_LINK_A",
                    "PACKING LIST · ALL LINK（A套收款用）",
                    "PL_ALL_LINK_A",
                    "STAR EVERLAST",
                ),
                DocumentVariant(
                    "ALL_LINK_B",
                    "PACKING LIST · ALL LINK（B套做账用）",
                    "PL_ALL_LINK_B",
                    "STAR EVERLAST_B",
                ),
                DocumentVariant(
                    "EMAX",
                    "PACKING LIST · EMAX PTE",
                    "PL_EMAX",
                    "STAR EVERLAST_EMAX",
                ),
            ),
        }
        return variants_map.get((document_type, seller), ())

    def shipment_quantity_for_row(
        self, row: Mapping[str, object], schema: BaseSchema
    ) -> tuple[object | None, str]:
        invoice_no = str(row.get(schema.field("PO record", "inv_no")) or "")
        match = re.search(r"(?<!\d)(20\d{2}(?:0[1-9]|1[0-2]))", invoice_no)
        invoice_month = match.group(1) if match else None

        # 扫描所有 6 位年月列（如 202601–202612），收集非空且大于 0 的出货列。
        non_empty: list[tuple[str, object]] = []
        for col, raw in row.items():
            if not re.fullmatch(r"20\d{2}(?:0[1-9]|1[0-2])", str(col)):
                continue
            if raw is None or raw == "":
                continue
            try:
                if Decimal(str(raw).strip()) <= 0:
                    continue
            except Exception:
                pass
            non_empty.append((str(col), raw))

        # 1) 仅有唯一非空出货月列时直接取该列（兼容发票号沿用 PI 日期而跨月出货）。
        if len(non_empty) == 1:
            col, val = non_empty[0]
            return val, col

        # 2) 多列非空时优先按 INVOICE# 中的 YYYYMM 精确匹配；未命中时不猜测。
        if len(non_empty) > 1 and invoice_month is not None:
            for col, val in non_empty:
                if col == invoice_month:
                    return val, col
            return None, invoice_month

        fallback_col = invoice_month or schema.field("PO record", "ship_qty")
        return None, fallback_col

    def uses_po_record_unit_price(self, document_type: str) -> bool:
        return document_type == "INVOICE"

    def price_segment(self, document_type: str, seller: str, buyer: str) -> tuple[str, str]:
        if document_type == "PO" and seller == "EMAX PTE":
            return "STAR EVERLAST_EMAX", "EMAX PTE"
        if document_type == "PO" and seller == "STAR EVERLAST":
            return "GS OD", "STAR EVERLAST"
        return seller, buyer

    def document_date_for_lines(
        self,
        lines: tuple[OrderLine, ...],
        document_type: str,
        seller: str,
    ) -> date | None:
        _ = seller
        if document_type in {"PI", "PO"}:
            # 严格取 PO RECORD B列 ORDER DATE；为空时留空，不做回退。
            return next((line.order_date for line in lines if line.order_date), None)
        return None

    def party_address_overrides(
        self,
        lines: tuple[OrderLine, ...],
        document_type: str,
        seller: str,
    ) -> Mapping[str, str]:
        if seller != "ALL LINK" or document_type not in {"PI", "INVOICE", "PL"}:
            return MappingProxyType({})
        first_po = next((line.po_no.strip().upper() for line in lines if line.po_no.strip()), "")
        if first_po.startswith("M"):
            address = _FOLSOM_NJ_ADDRESS
        elif first_po.startswith(("F", "TF")):
            address = _FOLSOM_FL_ADDRESS
        else:
            return MappingProxyType({})
        return MappingProxyType(
            {
                "bill_to": address[0],
                "bill_to_line2": address[1],
                "bill_to_line3": address[2],
                "bill_to_line4": address[3],
                "ship_to": address[0],
                "ship_to_line2": address[1],
                "ship_to_line3": address[2],
                "ship_to_line4": address[3],
            }
        )

    def pi_no_for_lines(
        self, lines: tuple[OrderLine, ...], seller: str, po_no: str
    ) -> tuple[str | None, str | None]:
        _ = (seller, po_no)
        return next((line.pi_no for line in lines if line.pi_no), None), "PI#"

    def invoice_no_for_line(self, line: OrderLine, document_type: str, seller: str) -> str | None:
        _ = (document_type, seller)
        return line.invoice_no

    def header_ex_factory_date_for_line(
        self, line: OrderLine, document_type: str, seller: str
    ) -> date | None:
        _ = (document_type, seller)
        return line.po_ex_factory_date

    def line_ex_factory_date_for_line(
        self, line: OrderLine, document_type: str, seller: str
    ) -> date | None:
        _ = (document_type, seller)
        return line.po_ex_factory_date

    def ex_factory_source(self, document_type: str, seller: str, scope: str) -> tuple[str, str]:
        _ = (document_type, seller, scope)
        return "PO record", "final_ex_factory_date"

    def line_description_for_document(
        self,
        line: OrderLine,
        document_type: str,
        seller: str,
        price_seller: str | None = None,
    ) -> str | None:
        _ = seller
        if document_type == "INVOICE" and price_seller in {
            "EMAX PTE_TOOLING",
            "EMAX PTE_TOOLING_INTERNAL",
        }:
            return line.tooling_description or ""
        if document_type in {"INVOICE", "PL"} and price_seller == "STAR EVERLAST_B":
            return line.commission_description or ""
        return None

    def packing_values_for_line(
        self, line: OrderLine, quantity: Decimal
    ) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
        product = line.product
        carton_size = product.carton_qty
        cartons = (
            (quantity / carton_size).to_integral_value(rounding=ROUND_CEILING)
            if carton_size is not None and carton_size > 0
            else None
        )
        net = (
            (product.net_weight * cartons).quantize(Decimal("0.0001"))
            if product.net_weight is not None and cartons is not None
            else None
        )
        gross = (
            (product.gross_weight * cartons).quantize(Decimal("0.0001"))
            if product.gross_weight is not None and cartons is not None
            else None
        )
        cbm = (
            (product.cbm * cartons).quantize(Decimal("0.000001"))
            if product.cbm is not None and cartons is not None
            else None
        )
        return cartons, net, gross, cbm

    def packing_weight_source_for_line(self, line: OrderLine, field: str) -> tuple[str, str, str]:
        _ = line
        label = "N/W" if field == "net_weight" else "G/W"
        return "DATA BASE", field, f"CTNS × DATA BASE {label}"


def create_folsom_profile() -> CustomerProfile:
    root = profile_root("folsom")
    manifest = load_profile_manifest(root)
    path = root / "profile.yaml"
    profile_id = manifest_string(manifest, "profile_id", path)
    if profile_id != "folsom":
        raise InvalidProfileError(f"FOLSOM manifest profile_id 不匹配：{path}")
    schema_path, template_root, mapping_root, sellers, mappings = load_profile_assets(
        root, manifest
    )
    schema = load_base_schema(schema_path)
    return CustomerProfile(
        profile_id=profile_id,
        display_name=manifest_string(manifest, "display_name", path),
        version=manifest_string(manifest, "version", path),
        assets=ProfileAssets(root, schema_path, template_root, mapping_root, sellers, mappings),
        schema=schema,
        rules=FolsomRules(
            po_price_columns=MappingProxyType(dict(schema.price_columns)),
            data_base_price_columns=MappingProxyType(dict(schema.data_base_price_columns)),
        ),
        capabilities=ProfileCapabilities(
            sellers=("ALL LINK", "EMAX PTE", "STAR EVERLAST", "GS OD"),
            supported_documents_by_seller={
                "ALL LINK": ("PI", "PO", "INVOICE", "PL"),
                "EMAX PTE": ("PI", "PO", "INVOICE", "PL"),
                "STAR EVERLAST": ("PI", "PO", "INVOICE", "PL"),
                "GS OD": ("PI", "INVOICE", "PL"),
            },
        ),
    )
