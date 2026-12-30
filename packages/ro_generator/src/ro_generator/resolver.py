"""PO resolver：把 base 文件解析成 OrderLine 列表。

职责（产品方案 §10）：
- 从 DATA BASE 建立 SAP → Product 索引（含按品类的价格矩阵）
- 按 PO 号过滤 PO record 行
- 每行 join 产品、读客户PO/PO record 中的数量与出货口径、读发票金额
- 公式列（CTNS/TOTAL CBM）按 §10.4 公式回退
- 缺关键字段（SAP、客户PO Order Quantity、SAP 不在 DATA BASE）报阻断错误

base 表中的列名通过 base_schema.yaml 的 field_aliases 映射。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Final, cast

from ro_generator.models import OrderLine, Product, ValidationMessage
from ro_generator.order_constraints import (
    constraint_alerts_by_sap,
    validate_customer_order_constraints,
)
from ro_generator.price_options import PriceBook, load_price_book
from ro_generator.profiles.base import CustomerProfile
from ro_generator.profiles.runtime import current_rules, current_schema, profile_scope
from ro_generator.schema import CATEGORY_NAMES, SELLER_PRICE_COLUMNS, SELLER_TO_BUYER
from ro_generator.seller_filter import int_or_none
from ro_generator.workbook_reader import ROW_NUMBER_KEY, WorkbookReader, row_decimal_places

# —————————————————————————————————————
# 校验消息 code
# —————————————————————————————————————

CODE_PO_NOT_FOUND: Final = "PO_NOT_FOUND"
CODE_SAP_MISSING: Final = "SAP_MISSING"
CODE_SAP_NOT_IN_DATA_BASE: Final = "SAP_NOT_IN_DATA_BASE"
CODE_QTY_MISSING: Final = "QTY_MISSING"
CODE_QTY_INVALID: Final = "QTY_INVALID"
# Material 命中多行但 Item 无法唯一对位（ITEM LINE# 为空或客户PO 无对应 Item）。
CODE_QTY_ITEM_MISMATCH: Final = "QTY_ITEM_MISMATCH"
CODE_NO_PRICES: Final = "NO_PRICES"
# options 表自身的数据问题（半行断点等）；与单据无关，故在 resolver 层告警。
# 逐行逐段的版本解析失败在 document_model 层告警，见 CODE_PRICE_VERSION_UNRESOLVED。
CODE_OPTIONS_TABLE_ISSUE: Final = "OPTIONS_TABLE_ISSUE"
CODE_FORMULA_FALLBACK: Final = "FORMULA_FALLBACK"
CUSTOMER_PO_ONLY_ROW_KEY: Final = "__customer_po_only__"


# —————————————————————————————————————
# 字段别名快捷方式
# —————————————————————————————————————


def _po(key: str) -> str:
    return current_schema().field("PO record", key)


def _cp(key: str) -> str:
    return current_schema().field("客户PO", key)


def _db_sheet() -> str:
    return current_schema().sheet("DATA BASE").name


def _po_sheet() -> str:
    return current_schema().sheet("PO record").name


def _cp_sheet() -> str:
    return current_schema().sheet("客户PO").name


# PO record 价格列，从 (seller, buyer) → 列名
PO_PRICE_COLUMNS: Final[dict[tuple[str, str], str]] = {
    (seller, SELLER_TO_BUYER[seller]): col for seller, col in SELLER_PRICE_COLUMNS.items()
}


# —————————————————————————————————————
# 公开 API
# —————————————————————————————————————


@dataclass(frozen=True)
class ResolveResult:
    lines: tuple[OrderLine, ...]
    messages: tuple[ValidationMessage, ...]


def resolve_po_lines(
    reader: WorkbookReader,
    po_no: str,
    *,
    products: dict[str, Product] | None = None,
    row_filter: Callable[[dict[str, object]], bool] | None = None,
    profile: CustomerProfile | None = None,
) -> ResolveResult:
    """解析指定 PO 号的所有订单行，并可显式绑定 Customer Profile。"""

    if profile is None:
        return _resolve_po_lines(reader, po_no, products=products, row_filter=row_filter)
    with profile_scope(profile):
        return _resolve_po_lines(reader, po_no, products=products, row_filter=row_filter)


def _resolve_po_lines(
    reader: WorkbookReader,
    po_no: str,
    *,
    products: dict[str, Product] | None = None,
    row_filter: Callable[[dict[str, object]], bool] | None = None,
) -> ResolveResult:
    """解析指定 PO 号的所有订单行。

    可通过 `products` 参数传入预构建的 DATA BASE 索引，避免重复读取。
    """
    price_book = load_price_book(reader, current_schema())
    if products is None:
        products = build_product_index(reader, price_book=price_book)
    rows = _read_po_record_rows(reader, po_no)
    if row_filter is not None:
        filtered_rows = tuple(row for row in rows if row_filter(row))
        if filtered_rows:
            rows = filtered_rows
    customer_po_rows = _read_customer_po_rows(reader, po_no)
    return resolve_po_rows(
        tuple(rows),
        products,
        po_no=po_no,
        customer_po_rows=customer_po_rows,
        price_book=price_book,
    )


def resolve_po_rows(
    rows: tuple[dict[str, object], ...],
    products: dict[str, Product],
    po_no: str | None = None,
    *,
    customer_po_rows: tuple[dict[str, object], ...] = (),
    require_customer_po: bool = True,
    profile: CustomerProfile | None = None,
    price_book: PriceBook | None = None,
) -> ResolveResult:
    """从已过滤的 PO record 行解析订单行，并可显式绑定 Profile。"""

    if profile is None:
        return _resolve_po_rows(
            rows,
            products,
            po_no=po_no,
            customer_po_rows=customer_po_rows,
            require_customer_po=require_customer_po,
            price_book=price_book,
        )
    with profile_scope(profile):
        return _resolve_po_rows(
            rows,
            products,
            po_no=po_no,
            customer_po_rows=customer_po_rows,
            require_customer_po=require_customer_po,
            price_book=price_book,
        )


def _resolve_po_rows(
    rows: tuple[dict[str, object], ...],
    products: dict[str, Product],
    po_no: str | None = None,
    *,
    customer_po_rows: tuple[dict[str, object], ...] = (),
    require_customer_po: bool = True,
    price_book: PriceBook | None = None,
) -> ResolveResult:
    """从已过滤的 PO record 行解析 OrderLine 列表。

    缓存路径入口：调用方通过 snapshot 获取预过滤的 rows 和 products，
    不再经过 WorkbookReader。

    当 require_customer_po=False 时，客户 PO 缺失不阻断行解析，
    适用于仅需 INV#、SHIP QTY 等字段的发票分组场景。
    """
    if not rows:
        if po_no is not None:
            return ResolveResult(
                lines=(),
                messages=(
                    ValidationMessage(
                        kind="blocking_error",
                        code=CODE_PO_NOT_FOUND,
                        message=f"PO 号 {po_no!r} 在 PO record 中不存在",
                        sheet=_po_sheet(),
                    ),
                ),
            )
        return ResolveResult(lines=(), messages=())

    lines: list[OrderLine] = []
    messages: list[ValidationMessage] = []
    customer_po_lookup = _build_customer_po_lookup(customer_po_rows)
    for row in rows:
        line, row_msgs = _resolve_row(row, products, customer_po_lookup, require_customer_po)
        messages.extend(row_msgs)
        if line is not None:
            lines.append(line)
    if require_customer_po:
        constraint_messages = validate_customer_order_constraints(
            customer_po_rows,
            products,
            target_saps={line.sap for line in lines},
            checks=current_rules().order_constraint_checks,
            schema=current_schema(),
        )
        messages.extend(constraint_messages)
        alerts_by_sap = constraint_alerts_by_sap(constraint_messages)
        if alerts_by_sap:
            lines = [
                replace(
                    line,
                    quantity_constraint_codes=tuple(
                        code for code, _ in alerts_by_sap.get(line.sap, ())
                    ),
                    quantity_constraint_messages=tuple(
                        text for _, text in alerts_by_sap.get(line.sap, ())
                    ),
                )
                for line in lines
            ]
    if price_book is not None:
        # 行级版本解析只写数据，不产告警：resolver 不知道调用方要装配哪个
        # 单据和卖方，在这里告警会把 EMAX PI 的问题带进 GS PO 预览。
        # 逐行逐段的解析失败由 document_model 在已知单据上下文时告警。
        lines = _apply_price_book(lines, price_book)
        options_cfg = current_schema().price_options
        options_sheet = (
            current_schema().sheets[options_cfg.sheet].name
            if options_cfg is not None and options_cfg.sheet in current_schema().sheets
            else "options"
        )
        messages.extend(
            ValidationMessage(
                kind="warning",
                code=CODE_OPTIONS_TABLE_ISSUE,
                message=f"options 表数据问题：{issue}",
                sheet=options_sheet,
                severity="low",
            )
            for issue in price_book.issues
        )
    return ResolveResult(lines=tuple(lines), messages=tuple(messages))


# —————————————————————————————————————
# DATA BASE → Product 索引
# —————————————————————————————————————


def build_product_index(
    reader: WorkbookReader,
    *,
    profile: CustomerProfile | None = None,
    price_book: PriceBook | None = None,
) -> dict[str, Product]:
    """从 DATA BASE sheet 建立 SAP 到产品主数据的索引。

    `price_book` 为 None 时按需从 reader 构建（Profile 声明了 options 且
    sheet 存在时才有值）；其 collect_columns 决定 Product.data_base_prices
    需要采集哪些价格组列。
    """

    def _build() -> dict[str, Product]:
        book = price_book if price_book is not None else load_price_book(reader, current_schema())
        sheet = reader.read_sheet(current_schema().sheet("DATA BASE").name)
        return _build_product_index_from_rows(
            tuple(sheet.rows),
            extra_price_columns=book.collect_columns() if book is not None else (),
        )

    if profile is None:
        return _build()
    with profile_scope(profile):
        return _build()


def build_product_index_from_rows(
    rows: tuple[dict[str, object], ...],
    *,
    profile: CustomerProfile | None = None,
    extra_price_columns: tuple[str, ...] = (),
) -> dict[str, Product]:
    """从已读取的 DATA BASE 行建立 SAP 到产品主数据的索引。"""
    if profile is not None:
        with profile_scope(profile):
            return _build_product_index_from_rows(
                rows,
                extra_price_columns=extra_price_columns,
            )
    return _build_product_index_from_rows(rows, extra_price_columns=extra_price_columns)


def _build_product_index_from_rows(
    rows: tuple[dict[str, object], ...],
    *,
    extra_price_columns: tuple[str, ...] = (),
) -> dict[str, Product]:
    index: dict[str, Product] = {}
    active_schema = current_schema()
    active_rules = current_rules()
    for row in rows:
        sap = _str_or_none(row.get(active_schema.field("DATA BASE", "sap")))
        if not sap:
            continue
        category = active_rules.category_for_value(
            row.get(active_schema.field("DATA BASE", "category"))
        )
        if category is None:
            continue
        # 按品类读取 DATA BASE 中的价格（9 列：3 卖方 × 3 品类）
        prices: dict[str, Decimal] = {}
        cat_name = CATEGORY_NAMES.get(category, "")
        if cat_name:
            for price_key, col_name in active_schema.data_base_price_columns.items():
                seller_cat = price_key.split("/")
                if len(seller_cat) == 2 and seller_cat[1] == cat_name:
                    p = _decimal_from_row(row, col_name)
                    if p is not None:
                        prices[price_key] = p

        invoice_prices: dict[str, Decimal] = {}
        for price_key, col_name in active_schema.invoice_data_base_price_columns.items():
            p = _decimal_from_row(row, col_name)
            if p is not None:
                invoice_prices[price_key] = p

        # 价格组内全部列的值（PF options 版本规则按组选列后从这里取数）
        data_base_prices: dict[str, Decimal] = {}
        for col_name in extra_price_columns:
            p = _decimal_from_row(row, col_name)
            if p is not None:
                data_base_prices[col_name] = p

        component_prices: dict[str, Decimal] = {}
        for price_key, col_name in active_schema.data_base_component_price_columns.items():
            p = _decimal_from_row(row, col_name)
            if p is not None:
                component_prices[price_key] = p

        index[sap] = Product(
            sap=sap,
            description=_str_or_empty(row.get(active_schema.field("DATA BASE", "description"))),
            category=category,
            gs_model=_str_or_none(row.get(active_schema.field("DATA BASE", "gs_model"))),
            sub_category=_str_or_none(row.get(active_schema.field("DATA BASE", "sub_category"))),
            moq=int_or_none(row.get(active_schema.field("DATA BASE", "moq"))),
            fob_lt=int_or_none(row.get(active_schema.field("DATA BASE", "fob_lt"))),
            brand=_str_or_none(row.get(active_schema.field("DATA BASE", "brand"))),
            rfid=_str_or_none(row.get(active_schema.field("DATA BASE", "rfid"))),
            packing_type=_str_or_none(row.get(active_schema.field("DATA BASE", "packing_type"))),
            main_part_no=_str_or_none(row.get(active_schema.field("DATA BASE", "main_part_no"))),
            reel_sap=_str_or_none(row.get(active_schema.field("DATA BASE", "reel_sap"))),
            reel_description=_str_or_none(
                row.get(active_schema.field("DATA BASE", "reel_description"))
            ),
            inner_case_value=_decimal_from_row(
                row, active_schema.field("DATA BASE", "inner_case_value")
            ),
            carton_qty=_decimal_from_row(row, active_schema.field("DATA BASE", "carton_qty")),
            net_weight=_decimal_from_row(row, active_schema.field("DATA BASE", "net_weight")),
            gross_weight=_decimal_from_row(row, active_schema.field("DATA BASE", "gross_weight")),
            length=_decimal_from_row(row, active_schema.field("DATA BASE", "length")),
            width=_decimal_from_row(row, active_schema.field("DATA BASE", "width")),
            height=_decimal_from_row(row, active_schema.field("DATA BASE", "height")),
            cbm=_decimal_from_row(row, active_schema.field("DATA BASE", "cbm")),
            prices=prices,
            invoice_prices=invoice_prices,
            component_prices=component_prices,
            data_base_prices=data_base_prices,
        )
    return index


_build_product_index = build_product_index


# —————————————————————————————————————
# PO record 行解析
# —————————————————————————————————————


def _read_po_record_rows(
    reader: WorkbookReader,
    po_no: str,
) -> tuple[dict[str, object], ...]:
    sheet = reader.read_sheet(current_schema().sheet("PO record").name)
    target = po_no.strip()
    matched: list[dict[str, object]] = []
    for row in sheet.rows:
        cell_value = _str_or_none(row.get(_po("po_no")))
        if cell_value and cell_value == target:
            matched.append(row)
    return tuple(matched)


def _read_customer_po_rows(
    reader: WorkbookReader,
    po_no: str,
) -> tuple[dict[str, object], ...]:
    cp_sheet = reader.read_sheet(
        current_schema().sheet("客户PO").name,
        header_row=current_schema().sheet("客户PO").header_row,
        first_data_row=current_schema().sheet("客户PO").first_data_row,
    )
    purchasing_document_field = _cp("purchasing_document")
    target = po_no.strip()
    matched: list[dict[str, object]] = []
    for row in cp_sheet.rows:
        cell_value = _str_or_none(row.get(purchasing_document_field))
        if cell_value and cell_value == target:
            matched.append(row)
    return tuple(matched)


def _resolve_row(
    row: dict[str, object],
    products: dict[str, Product],
    customer_po_lookup: CustomerPoLookup,
    require_customer_po: bool = True,
) -> tuple[OrderLine | None, list[ValidationMessage]]:
    row_number = int_or_none(row.get(ROW_NUMBER_KEY))
    messages: list[ValidationMessage] = []

    sap = _str_or_none(row.get(_po("sap")))
    if not sap:
        messages.append(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_SAP_MISSING,
                message="行缺少 SAP Number",
                sheet=_po_sheet(),
                row=row_number,
                field=_po("sap"),
            )
        )
        return None, messages

    product = products.get(sap)
    if product is None:
        messages.append(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_SAP_NOT_IN_DATA_BASE,
                message=f"SAP {sap!r} 在 DATA BASE 中不存在",
                sheet=_db_sheet(),
                row=row_number,
                field=_po("sap"),
            )
        )
        return None, messages

    po_no = _str_or_none(row.get(_po("po_no"))) or ""
    item_line_no = _str_or_none(row.get(_po("item_line")))
    qty_row, qty_raw, qty_msg = _resolve_customer_po_quantity_entry(
        sap=sap,
        po_no=po_no,
        item_line_no=item_line_no,
        customer_po_lookup=customer_po_lookup,
    )
    if qty_msg is not None:
        if require_customer_po:
            messages.append(qty_msg)
            return None, messages
        # Invoice 视角不需要客户 PO 数量；客户 PO 缺失属业务常态，不刷噪音告警。
        # 仅当客户 PO 存在但 Item 对位歧义时保留低优先级提示。
        if qty_msg.code != CODE_QTY_MISSING:
            messages.append(
                ValidationMessage(
                    kind="warning",
                    code=qty_msg.code,
                    message=f"客户 PO 缺失，quantity 按 0 处理：{qty_msg.message}",
                    sheet=qty_msg.sheet,
                    row=qty_msg.row,
                    field=qty_msg.field,
                    severity="low",
                )
            )
        quantity: Decimal = Decimal("0")
    else:
        quantity = cast(Decimal, qty_raw)
        if not isinstance(quantity, Decimal):
            quantity = _decimal_or_none(
                qty_raw,
                decimal_places=(
                    row_decimal_places(qty_row, _cp("order_quantity"))
                    if qty_row is not None
                    else None
                ),
            )
            if quantity is None:
                messages.append(
                    ValidationMessage(
                        kind="blocking_error",
                        code=CODE_QTY_INVALID,
                        message=(
                            f"客户PO row {_row_label(qty_row)}（Material {sap}）的 "
                            f"Order Quantity 不是有效数字：{qty_raw!r}"
                        ),
                        sheet=_cp_sheet(),
                        row=_row_number(qty_row),
                        field=_cp("order_quantity"),
                    )
                )
                return None, messages

    # 价格与小计：从 DATA BASE 按主体 + Category 价格列读取
    prices, subtotals, price_msgs = _collect_prices(product, quantity)
    messages.extend(price_msgs)
    po_record_prices = _collect_po_record_prices(row)
    if not prices:
        messages.append(
            ValidationMessage(
                kind="warning",
                code=CODE_NO_PRICES,
                message=f"SAP {sap!r} 在所有链段下均无可用价格",
                sheet=_db_sheet(),
                row=None,
                field=next(iter(current_schema().data_base_price_columns.values()))
                if current_schema().data_base_price_columns
                else "price",
                severity="high",
            )
        )

    # 发票金额
    invoice_amounts = _collect_invoice_amounts(row)

    # 装箱字段（仅当 PO record 声明了对应列时才读取/回退；未声明的客户不回退、不告警）
    po_aliases = current_schema().po_record_fields
    if po_aliases.headers("carton_count"):
        carton_count, ctns_msg = _read_with_fallback(
            row,
            _po("carton_count"),
            lambda: _compute_ctns(quantity, product.carton_qty),
            row_number,
        )
        if ctns_msg is not None:
            messages.append(ctns_msg)
    else:
        carton_count = None
    if po_aliases.headers("total_cbm"):
        total_cbm, cbm_msg = _read_with_fallback(
            row,
            _po("total_cbm"),
            lambda: _compute_total_cbm(product, carton_count),
            row_number,
        )
        if cbm_msg is not None:
            messages.append(cbm_msg)
    else:
        total_cbm = None

    po_net_weight = _decimal_from_row(row, _po("net_weight"))
    po_gross_weight = _decimal_from_row(row, _po("gross_weight"))

    ship_qty_raw, ship_qty_field = current_rules().shipment_quantity_for_row(
        row,
        current_schema(),
    )

    line = OrderLine(
        po_no=_str_or_empty(row.get(_po("po_no"))),
        item_line_no=_resolve_customer_po_material(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
        ),
        cp_item=_resolve_cp_item(
            sap=sap,
            item_line_no=item_line_no,
            customer_po_lookup=customer_po_lookup,
        ),
        customer_po_no=_resolve_customer_po_field(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("purchasing_document"),
        ),
        customer_po_material=_resolve_customer_po_field(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("material"),
        ),
        sap=sap,
        description=product.description,
        category=product.category,
        quantity=quantity,
        customer_po_source_row=_row_number(qty_row),
        po_record_category=current_rules().category_for_value(row.get(_po("category"))),
        po_record_item_line_no=_str_or_empty(row.get(_po("item_line"))),
        product=product,
        ship_to=_resolve_ship_to(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
        ),
        manufacturer_address=_resolve_customer_po_field(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("manufacturer"),
        ),
        final_destination=_resolve_customer_po_field(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("final_destination"),
        ),
        brand=_str_or_none(row.get(_po("brand"))) or product.brand,
        invoice_no=_str_or_none(row.get(_po("inv_no"))),
        ship_qty=_decimal_or_none(
            ship_qty_raw,
            decimal_places=row_decimal_places(row, ship_qty_field),
        ),
        ship_qty_source_field=ship_qty_field,
        balance_qty=_decimal_or_none(row.get(_po("balance_qty"))),
        po_record_description=_str_or_none(row.get(_po("description"))),
        tooling_description=(
            _str_or_none(row.get(_po("tooling_description")))
            if po_aliases.headers("tooling_description")
            else None
        ),
        commission_description=(
            _str_or_none(row.get(_po("commission_description")))
            if po_aliases.headers("commission_description")
            else None
        ),
        customer_po_description=_resolve_customer_po_field(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("description"),
        ),
        customer_po_document_date=_resolve_customer_po_date(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("document_date"),
        ),
        customer_po_upc=_str_or_none(qty_row.get(_cp("upc"))) if qty_row else None,
        po_record_upc=_str_or_none(row.get(_po("upc"))),
        pi_no=_str_or_none(row.get(_po("pi_no"))),
        eta=_date_or_none(row.get(_po("eta"))),
        pi_eta=_date_or_str_or_none(row.get(_po("pi_eta"))),
        sk_ym_invoice_no=_str_or_none(row.get(_po("sk_ym_invoice_no"))),
        reel_sap=_str_or_none(row.get(_po("reel_sap"))) or product.reel_sap,
        reel_description=_str_or_none(row.get(_po("reel_description"))) or product.reel_description,
        e10_po=_str_or_none(row.get(_po("e10_po"))),
        ym_po=_str_or_none(row.get(_po("ym_po"))),
        carton_count=carton_count,
        net_weight=po_net_weight if po_net_weight is not None else product.net_weight,
        gross_weight=po_gross_weight if po_gross_weight is not None else product.gross_weight,
        total_cbm=total_cbm,
        po_net_weight=po_net_weight,
        po_gross_weight=po_gross_weight,
        prices=prices,
        subtotals=subtotals,
        po_record_prices=po_record_prices,
        invoice_amounts=invoice_amounts,
        # 日期字段：订单日期仍来自 PO record，出厂日期改为客户 PO 的 ship DATE
        order_date=_date_or_none(row.get(_po("order_date"))),
        delivery_date=_date_or_none(row.get(_po("delivery_date"))),
        confirmed_ex_factory_date=_resolve_customer_po_date(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            item_line_no=item_line_no,
            field_name=_cp("ship_date"),
        ),
        po_ex_factory_date=_date_or_none(row.get(_po("final_ex_factory_date"))),
        actual_ex_factory_date=_date_or_none(row.get(_po("actual_ex_factory_date"))),
        etd_on_board=_date_or_none(row.get(_po("etd_on_board"))),
        source_row=row_number,
    )
    return line, messages


CustomerPoLookup = tuple[
    dict[str, tuple[dict[str, object], ...]],
    tuple[dict[str, object], ...],
]


def _build_customer_po_lookup(
    customer_po_rows: tuple[dict[str, object], ...],
) -> CustomerPoLookup:
    by_material: dict[str, list[dict[str, object]]] = {}
    for row in customer_po_rows:
        material = _str_or_none(row.get(_cp("material")))
        if not material:
            continue
        by_material.setdefault(material, []).append(row)
    return (
        {material: tuple(rows) for material, rows in by_material.items()},
        customer_po_rows,
    )


def _resolve_ship_to(
    *,
    sap: str,
    customer_po_lookup: CustomerPoLookup,
    item_line_no: str | None = None,
) -> str | None:
    return _resolve_customer_po_field(
        sap=sap,
        customer_po_lookup=customer_po_lookup,
        item_line_no=item_line_no,
        field_name=_cp("ship_to"),
    )


def _resolve_customer_po_date(
    *,
    sap: str,
    customer_po_lookup: CustomerPoLookup,
    field_name: str,
    item_line_no: str | None = None,
) -> date | None:
    _, raw = _resolve_customer_po_raw_entry(
        sap=sap,
        customer_po_lookup=customer_po_lookup,
        item_line_no=item_line_no,
        field_name=field_name,
    )
    return _date_or_none(raw)


def _resolve_customer_po_material(
    *,
    sap: str,
    customer_po_lookup: CustomerPoLookup,
) -> str:
    return (
        _resolve_customer_po_field(
            sap=sap,
            customer_po_lookup=customer_po_lookup,
            field_name=_cp("material"),
        )
        or ""
    )


def _resolve_cp_item(
    *,
    sap: str,
    item_line_no: str | None,
    customer_po_lookup: CustomerPoLookup,
) -> str:
    """客户PO Item 值：Material 单行沿用；多行时按 ITEM LINE# 严格对位，无对位返回空。

    不走 `_matched_customer_po_rows` 的全表/首行回退：Item 本身是定位字段，
    回退到其他 Material 行或其他 Item 行都会显示错误的行号。
    """
    by_material, _ = customer_po_lookup
    material_matches = by_material.get(sap, ())
    if len(material_matches) == 1:
        return _str_or_empty(material_matches[0].get(_cp("item")))
    item_key = _normalize_item_key(item_line_no)
    if item_key is None:
        return ""
    item_field = _cp("item")
    for row in material_matches:
        if _normalize_item_key(row.get(item_field)) == item_key:
            return _str_or_empty(row.get(item_field))
    return ""


def _resolve_customer_po_raw_entry(
    *,
    sap: str,
    customer_po_lookup: CustomerPoLookup,
    field_name: str,
    item_line_no: str | None = None,
) -> tuple[dict[str, object] | None, object | None]:
    for row in _matched_customer_po_rows(
        sap=sap,
        customer_po_lookup=customer_po_lookup,
        item_line_no=item_line_no,
    ):
        raw = row.get(field_name)
        if raw is None or raw == "":
            continue
        return row, raw
    return None, None


def _resolve_customer_po_quantity_entry(
    *,
    sap: str,
    po_no: str,
    item_line_no: str | None,
    customer_po_lookup: CustomerPoLookup,
) -> tuple[dict[str, object] | None, object | None, ValidationMessage | None]:
    """按当前 SAP 精确匹配客户PO Material 后读取 Order Quantity。

    Material 命中单行时直接沿用（不校验 Item 对应关系，保持兼容）；
    命中多行时必须再用 PO record 的 ITEM LINE# 与客户PO Item 对位
    （归一化后比较，'00010' 与 '10' 等价），无法唯一对位时报阻断
    `QTY_ITEM_MISMATCH`，不静默取第一行的数量。
    """
    by_material, all_rows = customer_po_lookup
    if not all_rows:
        return (
            None,
            None,
            ValidationMessage(
                kind="blocking_error",
                code=CODE_QTY_MISSING,
                message=(
                    f"客户PO中没有 PO {po_no} 的记录，无法按 SAP {sap} "
                    "匹配 Material 并读取 Order Quantity"
                ),
                sheet=_cp_sheet(),
                row=None,
                field=_cp("purchasing_document"),
            ),
        )

    rows = by_material.get(sap, ())
    if not rows:
        return (
            None,
            None,
            ValidationMessage(
                kind="blocking_error",
                code=CODE_QTY_MISSING,
                message=(
                    f"客户PO中有 PO {po_no}，但没有 Material = {sap} 的行，无法读取 Order Quantity"
                ),
                sheet=_cp_sheet(),
                row=None,
                field=_cp("material"),
            ),
        )

    if len(rows) > 1:
        item_field = _cp("item")
        item_key = _normalize_item_key(item_line_no)
        row_labels = "、".join(_row_label(row) for row in rows)
        if item_key is None:
            return (
                None,
                None,
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_QTY_ITEM_MISMATCH,
                    message=(
                        f"客户PO中有 {len(rows)} 行 Material = {sap}（行 {row_labels}），"
                        "但 PO record 的 ITEM LINE# 为空，无法唯一确定 Order Quantity"
                    ),
                    sheet=_cp_sheet(),
                    row=None,
                    field=_po("item_line"),
                ),
            )
        item_rows = tuple(
            row for row in rows if _normalize_item_key(row.get(item_field)) == item_key
        )
        if not item_rows:
            return (
                None,
                None,
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_QTY_ITEM_MISMATCH,
                    message=(
                        f"客户PO中有 {len(rows)} 行 Material = {sap}（行 {row_labels}），"
                        f"但没有 Item = {item_line_no} 的行，无法唯一确定 Order Quantity"
                    ),
                    sheet=_cp_sheet(),
                    row=None,
                    field=item_field,
                ),
            )
        rows = item_rows

    field_name = _cp("order_quantity")
    for row in rows:
        raw = row.get(field_name)
        if raw is not None and raw != "":
            return row, raw, None

    first_row = rows[0]
    return (
        first_row,
        None,
        ValidationMessage(
            kind="blocking_error",
            code=CODE_QTY_MISSING,
            message=(
                f"客户PO row {_row_label(first_row)}（Material {sap}）的 "
                "Order Quantity 为空，请补齐后再生成"
            ),
            sheet=_cp_sheet(),
            row=_row_number(first_row),
            field=field_name,
        ),
    )


def _matched_customer_po_rows(
    *,
    sap: str,
    customer_po_lookup: CustomerPoLookup,
    item_line_no: str | None = None,
) -> tuple[dict[str, object], ...]:
    """客户PO 候选行：按 Material 匹配，命中多行时 Item 匹配行优先。

    Item 匹配只调整候选顺序（命中行在前），不丢回落行：Item 未命中或
    PO record ITEM LINE# 为空时仍返回全部 Material 匹配行，无匹配时回退全表。
    """
    by_material, all_rows = customer_po_lookup
    material_matches = by_material.get(sap, ())
    if len(material_matches) > 1:
        item_key = _normalize_item_key(item_line_no)
        if item_key is not None:
            item_field = _cp("item")
            matched: list[dict[str, object]] = []
            rest: list[dict[str, object]] = []
            for row in material_matches:
                target = matched if _normalize_item_key(row.get(item_field)) == item_key else rest
                target.append(row)
            if matched:
                return (*matched, *rest)
    return material_matches or all_rows


def _normalize_item_key(value: object) -> str | None:
    """归一化 Item 匹配键：SAP 风格 '00010' 与 '10'/10/10.0 视为同一行号。"""
    text = _str_or_none(value)
    if text is None:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text
    if number.is_nan() or number.is_infinite():
        return text
    if number != number.to_integral_value():
        return text
    try:
        return str(int(number))
    except (ValueError, OverflowError):
        return text


def _row_number(row: dict[str, object] | None) -> int | None:
    if row is None:
        return None
    return int_or_none(row.get(ROW_NUMBER_KEY))


def _row_label(row: dict[str, object] | None) -> str:
    row_number = _row_number(row)
    return str(row_number) if row_number is not None else "?"


def _resolve_customer_po_field(
    *,
    sap: str,
    customer_po_lookup: CustomerPoLookup,
    field_name: str,
    item_line_no: str | None = None,
) -> str | None:
    for row in _matched_customer_po_rows(
        sap=sap,
        customer_po_lookup=customer_po_lookup,
        item_line_no=item_line_no,
    ):
        value = _str_or_none(row.get(field_name))
        if value:
            return value

    return None


def _collect_prices(
    product: Product,
    quantity: Decimal,
) -> tuple[dict[tuple[str, str], Decimal], dict[tuple[str, str], Decimal], list[ValidationMessage]]:
    """从 DATA BASE 的按主体 + Category 价格矩阵读取价格，计算小计。"""
    prices: dict[tuple[str, str], Decimal] = {}
    subtotals: dict[tuple[str, str], Decimal] = {}
    rules = current_rules()
    for seller, buyer in rules.seller_to_buyer.items():
        segment = (seller, buyer)
        category_name = CATEGORY_NAMES.get(product.category, "")
        if not category_name:
            continue
        price_key = f"{seller}/{category_name}"
        price = product.prices.get(price_key)
        if price is None:
            continue
        prices[segment] = price
        subtotals[segment] = (price * quantity).quantize(Decimal("0.01"))
    return prices, subtotals, []


def _collect_po_record_prices(row: dict[str, object]) -> dict[tuple[str, str], Decimal]:
    """从当前 PO record 行读取按主体聚合的单价（SK/YM 共用同一列）。"""
    prices: dict[tuple[str, str], Decimal] = {}
    rules = current_rules()
    for seller, col_name in current_schema().price_columns.items():
        buyer = rules.buyer_for(seller)
        if buyer is None:
            continue
        price = _decimal_from_row(row, col_name)
        if price is not None:
            prices[(seller, buyer)] = price
    return prices


def _collect_invoice_amounts(row: dict[str, object]) -> dict[str, Decimal]:
    """从 PO record 读取各链段的发票金额。"""
    amounts: dict[str, Decimal] = {}
    for key, col_name in current_schema().invoice_amount_columns.items():
        v = _decimal_from_row(row, col_name)
        if v is not None:
            amounts[key] = v
    return amounts


def _read_with_fallback(
    row: dict[str, object],
    field_name: str,
    fallback_fn: Callable[[], Decimal | None],
    row_number: int | None,
) -> tuple[Decimal | None, ValidationMessage | None]:
    raw = row.get(field_name)
    if raw is not None and raw != "":
        value = _decimal_or_none(raw, decimal_places=row_decimal_places(row, field_name))
        if value is not None:
            return value, None
    computed = fallback_fn()
    if computed is not None:
        if row.get(CUSTOMER_PO_ONLY_ROW_KEY) is True:
            return computed, None
        msg = ValidationMessage(
            kind="warning",
            code=CODE_FORMULA_FALLBACK,
            message=f"字段 {field_name!r} 为空，使用公式回退计算",
            sheet=_po_sheet(),
            row=row_number,
            field=field_name,
            severity="high",
        )
        return computed, msg
    return None, None


def _apply_price_book(
    lines: list[OrderLine],
    price_book: PriceBook,
) -> list[OrderLine]:
    """按 options 版本规则逐行解析 PI / Invoice 的 DATA BASE 单价。

    - PI：`BALANCE QTY` 有值且小于客户PO `Order Quantity` 且 `INV#` 非空
      （已发货已签收）的行沿用上次发货的发票价，按 `{卖方}-INV` 键 +
      本行 `ACTUAL EX FACTORY` 匹配断点；其余行（BALANCE QTY 空、等于
      订单量、或已发货但 INV# 空的在途行）按 `{卖方}-PI` 键 + 客户 PO
      的 `PO Creation Date` 匹配生效断点。
    - Invoice：按 PO record 的 ACTUAL EX FACTORY 匹配生效断点。
    - 命中的版本标签字面匹配 DATA BASE 行 1 分组标签，取组内 COMBO 列。
    - PO / PL 不在此处理，仍由 profile 静态列配置驱动。

    版本价一律写入 `pi_prices` / `invoice_prices` 这两个行级字典，**不回写**
    `line.prices`：后者是 PO 的取价来源，两者共用 (seller, buyer) 段键，
    回写会让 PO 读到 PI 的版本价。选中列在该产品行为空时不填值，由单据
    装配层按缺价处理，绝不静默沿用静态列旧值。
    """
    rules = current_rules()
    updated: list[OrderLine] = []
    for line in lines:
        pi_prices = dict(line.pi_prices)
        invoice_prices = dict(line.invoice_prices)
        sources = dict(line.price_sources)
        resolved_component_prices = dict(line.resolved_component_prices)

        for seller, buyer in rules.seller_to_buyer.items():
            segment = (seller, buyer)

            if price_book.key_for("PI", seller) is not None:
                invoiced_shipment = line.has_invoiced_shipment
                pi = price_book.resolve(
                    "INVOICE" if invoiced_shipment else "PI",
                    seller,
                    line.actual_ex_factory_date
                    if invoiced_shipment
                    else line.customer_po_document_date,
                )
                sources[("PI", seller)] = pi
                if pi.column is not None:
                    value = line.product.data_base_prices.get(pi.column)
                    if value is not None:
                        pi_prices[segment] = value

            if price_book.key_for("INVOICE", seller) is None:
                continue
            inv = price_book.resolve("INVOICE", seller, line.actual_ex_factory_date)
            sources[("INVOICE", seller)] = inv
            if inv.column is None:
                continue
            value = line.product.data_base_prices.get(inv.column)
            if value is not None:
                invoice_prices[segment] = value
            if inv.group is not None:
                # 组件拆分价跟随所选版本组（如 GS Invoice 的 rod/reel 成本列）
                for comp_key in rules.data_base_component_price_columns:
                    comp_seller, _, comp_cat = comp_key.partition("/")
                    if comp_seller != seller:
                        continue
                    comp_col = getattr(inv.group, comp_cat, None)
                    if comp_col is None:
                        continue
                    comp_value = line.product.data_base_prices.get(comp_col)
                    if comp_value is not None:
                        resolved_component_prices[comp_key] = comp_value

        updated.append(
            replace(
                line,
                pi_prices=pi_prices,
                invoice_prices=invoice_prices,
                price_sources=sources,
                resolved_component_prices=resolved_component_prices,
            )
        )
    return updated


# —————————————————————————————————————
# 公式
# —————————————————————————————————————


def _compute_ctns(quantity: Decimal, carton_qty: Decimal | None) -> Decimal | None:
    if carton_qty is None or carton_qty == 0:
        return None
    from math import ceil

    return Decimal(ceil(int(quantity / carton_qty)))


def _compute_total_cbm(product: Product, carton_count: Decimal | None) -> Decimal | None:
    if carton_count is None:
        return None
    if product.length is None or product.width is None or product.height is None:
        return None
    cbm = (product.length * product.width * product.height) / Decimal("1000000")
    return (cbm * carton_count).quantize(Decimal("0.0001"))


# —————————————————————————————————————
# 小工具
# —————————————————————————————————————


def _str_or_none(value: object) -> str | None:
    if isinstance(value, str):
        s = value.strip()
        return s or None
    if value is not None:
        s = str(value).strip()
        return s or None
    return None


def _str_or_empty(value: object) -> str:
    return _str_or_none(value) or ""


def _decimal_from_row(row: dict[str, object], field_name: str) -> Decimal | None:
    return _decimal_or_none(row.get(field_name), decimal_places=row_decimal_places(row, field_name))


def _decimal_or_none(value: object, *, decimal_places: int | None = None) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, (int, float)):
        try:
            decimal_value = Decimal(str(value))
        except InvalidOperation:
            return None
    elif isinstance(value, str):
        try:
            cleaned = value.strip().replace(",", "").replace(" ", "")
            decimal_value = Decimal(cleaned)
        except InvalidOperation:
            return None
    else:
        return None
    if decimal_places is None:
        return decimal_value
    quantizer = Decimal("1").scaleb(-decimal_places)
    return decimal_value.quantize(quantizer)


def _date_or_none(value: object) -> date | None:
    """尝试将单元格值转为 date。支持 datetime、date、字符串。"""
    if value is None:
        return None
    from datetime import datetime as dt

    if isinstance(value, dt):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y"):
            try:
                return dt.strptime(value.strip(), fmt).date()
            except ValueError:
                continue
    return None


def _date_or_str_or_none(value: object) -> date | str | None:
    """优先转为 date；无法解析为单一日期时保留非空文本（如分批交期说明）。"""
    parsed = _date_or_none(value)
    if parsed is not None:
        return parsed
    return _str_or_none(value)


__all__ = [
    "CODE_FORMULA_FALLBACK",
    "CODE_NO_PRICES",
    "CODE_OPTIONS_TABLE_ISSUE",
    "CODE_PO_NOT_FOUND",
    "CODE_QTY_INVALID",
    "CODE_QTY_ITEM_MISMATCH",
    "CODE_QTY_MISSING",
    "CODE_SAP_MISSING",
    "CODE_SAP_NOT_IN_DATA_BASE",
    "CUSTOMER_PO_ONLY_ROW_KEY",
    "PO_PRICE_COLUMNS",
    "ResolveResult",
    "build_product_index",
    "build_product_index_from_rows",
    "resolve_po_lines",
    "resolve_po_rows",
]
