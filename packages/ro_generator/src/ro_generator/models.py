"""核心包领域模型。

设计原则：
- 全部冻结 dataclass（`frozen=True`），不可变，避免下游意外修改。
- 金额一律 `Decimal`，禁止 float（精度丢失风险）。
- 日期一律 `date`（不带时区）；时间戳由调用方自管。
- 与 Excel 单元格无任何耦合——renderer 通过 mapping 决定写到哪个单元格，
  这些 dataclass 本身不知道自己会被写到 B17 还是 C18。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from ro_generator.source_index import SourceIndex

# —————————————————————————————————————
# 校验消息
# —————————————————————————————————————

# 校验输出的三大类（产品方案 §11.1）
ValidationKind = Literal["blocking_error", "warning", "missing_input"]

# 警告严重度（产品方案 §11.2）
WarningSeverity = Literal["high", "low"]


@dataclass(frozen=True)
class ValidationMessage:
    """校验输出的统一载体。

    `kind` 决定它是阻断错误、警告还是缺信息。`code` 是稳定的机器可识别标识，
    UI / CLI 据此决定如何呈现；`message` 是给人看的中文说明。
    `severity` 仅在 `kind == "warning"` 时使用。
    """

    kind: ValidationKind
    code: str
    message: str
    sheet: str | None = None
    row: int | None = None  # 1-based，对应 openpyxl 行号
    field: str | None = None
    severity: WarningSeverity | None = None
    sap: str | None = None


# —————————————————————————————————————
# 产品主数据
# —————————————————————————————————————


@dataclass(frozen=True)
class Product:
    """`DATA BASE` 一行解析结果。

    `prices` 的 key 形如 `"GS PTE/combo"`，由 `(seller_or_chain, category_name)` 拼成，
    具体规则在 resolver 里集中处理。值缺失时不放入字典，真实零价保留。
    """

    sap: str
    description: str
    category: int  # 见 schema.CATEGORY_*

    # 可选字段（缺失时为 None 或空 dict）
    gs_model: str | None = None
    sub_category: str | None = None  # SUB-CATEGORY
    moq: int | None = None
    fob_lt: int | None = None
    brand: str | None = None
    rfid: str | None = None
    packing_type: str | None = None  # `包装` 列：carton / box / bulk / clam
    main_part_no: str | None = None  # `主件编号`
    reel_sap: str | None = None  # Reel SAP
    reel_description: str | None = None  # Reel Description

    # 装箱与物流
    inner_case_value: Decimal | None = None
    carton_qty: Decimal | None = None  # `round value` 外箱装箱数
    net_weight: Decimal | None = None
    gross_weight: Decimal | None = None
    length: Decimal | None = None
    width: Decimal | None = None
    height: Decimal | None = None
    cbm: Decimal | None = None

    # 价格表（key 由 resolver 定义，例 "GS PTE/combo"）
    prices: dict[str, Decimal] = field(default_factory=dict)
    invoice_prices: dict[str, Decimal] = field(default_factory=dict)
    # Combo 成本拆分价格（key 由 Profile 配置定义，例如 "GS PTE/rod"）。
    # 只有声明了对应来源列且单元格有值时才会填充；缺失时不推断。
    component_prices: dict[str, Decimal] = field(default_factory=dict)
    # DATA BASE 价格组内全部列的值（normalized 行2表头 → 值）。
    # 供 options 价格版本规则按选中组的列名取数；无价格组的 Profile 恒为空。
    data_base_prices: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class PriceGroup:
    """DATA BASE 行1分组标签对应的一组价格列。

    `combo`/`rod`/`reel` 为行2规范化表头名；None 表示组内没有该列。
    """

    label: str
    combo: str | None = None
    rod: str | None = None
    reel: str | None = None


@dataclass(frozen=True)
class ResolvedPrice:
    """单行单价的取值解析记录（PF options 价格版本规则）。

    kind:
    - "options"：按 options sheet 断点命中版本组，`column` 为组内 COMBO 列。
    - "missing"：断点表/版本标签/组列任一缺失，未取到价。
    """

    kind: str
    option_key: str | None = None
    line_date: date | None = None
    date_field: str | None = None
    breakpoint: date | None = None
    version_label: str | None = None
    group: PriceGroup | None = None
    column: str | None = None


def price_source_document(document_type: str) -> str:
    """把单据类型归一到 `OrderLine.price_sources` 使用的单据族键。

    PL 与 Invoice 共用同一份版本解析记录（同一张发票的同一批价格），
    因此两者都映射到 `"INVOICE"`。
    """
    return "INVOICE" if document_type in {"INVOICE", "PL"} else document_type


@dataclass(frozen=True)
class CostBreakdownItem:
    """Combo 成本拆分中的一个组件价格。"""

    component: str
    unit_price: Decimal
    source_field: str


# —————————————————————————————————————
# 订单行
# —————————————————————————————————————


@dataclass(frozen=True)
class OrderLine:
    """`PO record` 一行解析结果，已与 `DATA BASE` 中的产品 join。

    `subtotals` 是按链段预计算的小计，方便下游不同视图直接取用：
    `{ "SK/YM->GS PTE": Decimal("3280.00"), "GS PTE->EMAX PTE": ..., ... }`。

    `ship_qty` 是该行 INV# 对应的已出货数量（替代旧版的月度出货分列）。

    `source_row` 是该行在 `PO record` sheet 中的 1-based 行号，供双向溯源
    索引（产品方案 §4.4）使用。
    """

    po_no: str
    item_line_no: str
    sap: str
    description: str
    category: int
    quantity: Decimal

    # 完整的产品链接，方便下游不再重复查表
    product: Product

    # 可选业务字段
    po_record_category: int | None = None
    po_record_item_line_no: str = ""  # PO record "ITEM LINE#" 列
    cp_item: str = ""  # 客户PO "Item" 列，SK/YM PI 模板"PO item Line Number"来源
    customer_po_no: str | None = None  # 客户PO "PO#" 列
    customer_po_material: str | None = None  # 客户PO "Material" 列
    customer_po_source_row: int | None = None  # 实际匹配的客户PO行，标识完整订单数量来源
    ship_to: str | None = None
    manufacturer_address: str | None = None  # 客户PO "manufacturer" 列
    final_destination: str | None = None  # 客户PO "final destination" 列
    brand: str | None = None
    invoice_no: str | None = None  # `INV#`
    ship_qty: Decimal | None = None  # SHIP QTY
    ship_qty_source_field: str | None = None  # 实际出货数量来源列（PF 为 2601–2612）
    balance_qty: Decimal | None = None  # BALANCE QTY
    po_record_description: str | None = None
    tooling_description: str | None = None
    commission_description: str | None = None
    customer_po_description: str | None = None  # 客户PO "Material Description" 列
    customer_po_document_date: date | None = None  # 客户PO "PO Creation Date" 列
    customer_po_upc: str | None = None
    po_record_upc: str | None = None
    pi_no: str | None = None
    eta: date | None = None
    pi_eta: date | str | None = None
    sk_ym_invoice_no: str | None = None  # SK/YM INVOICE NO.
    reel_sap: str | None = None
    reel_description: str | None = None
    e10_po: str | None = None  # SK 工厂 PO 号 (PO record Q列)
    ym_po: str | None = None  # YM 工厂 PO 号 (PO record R列)

    # 日期
    order_date: date | None = None
    delivery_date: date | None = None
    confirmed_ex_factory_date: date | None = None
    po_ex_factory_date: date | None = None  # PO record "FINAL EX-FACTORY DATE"，SK/YM PI 使用
    actual_ex_factory_date: date | None = None
    etd_on_board: date | None = None

    # 装箱（部分字段在 PO record 中维护，部分回退到 product）
    carton_count: Decimal | None = None  # CTNS
    net_weight: Decimal | None = None
    gross_weight: Decimal | None = None
    total_cbm: Decimal | None = None
    # PO RECORD 订单总净重/毛重。缺失为 None，不把 DATA BASE 单箱值填进来。
    po_net_weight: Decimal | None = None
    po_gross_weight: Decimal | None = None

    # 单价快照（按 (seller, buyer) 建索引，已选定本行 category 对应的列）。
    # 这是 Profile 静态价格列的取值，PO 单据始终读它；PI/Invoice 若启用了
    # options 版本规则，必须读下面的行级 dict，不得回写污染本字段。
    prices: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    subtotals: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    # PI 单据的行级单价（PF options 规则按 PO Creation Date 逐行解析）
    pi_prices: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    # Invoice 单据的行级单价（PF options 规则按 ACTUAL EX FACTORY 逐行解析）
    invoice_prices: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    # 各单据族单价的取值解析记录，键为 (单据族, seller)：
    # {("PI", "GS PTE"): ResolvedPrice, ("INVOICE", "EMAX PTE"): ...}
    price_sources: dict[tuple[str, str], ResolvedPrice] = field(default_factory=dict)
    # Invoice 组件拆分价（PF options 规则按所选版本组逐行解析；
    # 键同 data_base_component_price_columns，如 "GS PTE/rod"）
    resolved_component_prices: dict[str, Decimal] = field(default_factory=dict)
    # PO record 按主体聚合的单价（不按 Category）；RO Invoice 使用当前出货行上的值
    po_record_prices: dict[tuple[str, str], Decimal] = field(default_factory=dict)

    # 各链段发票金额
    invoice_amounts: dict[str, Decimal] = field(default_factory=dict)

    # 双向溯源（产品方案 §4.4）
    source_row: int | None = None
    # PF 客户订单 MOQ/整箱提醒；空表示该规格通过检查或当前 Profile 未启用。
    quantity_constraint_codes: tuple[str, ...] = ()
    quantity_constraint_messages: tuple[str, ...] = ()

    @property
    def has_invoiced_shipment(self) -> bool:
        """PF 已发货且有发票号的判定，供 PI 选行与价格路由共同使用。"""
        return (
            self.balance_qty is not None
            and self.balance_qty < self.quantity
            and bool(self.invoice_no)
        )


# —————————————————————————————————————
# 文档请求与结果
# —————————————————————————————————————

# 单据类型
DocumentType = Literal["PI", "PO", "INVOICE", "PL", "CI", "RO_PL"]


@dataclass(frozen=True)
class DocumentRequest:
    """一次装配请求。

    seller 可空：留给 resolver 在数据可推断单段时自动填，否则返回 needs_input。
    buyer 始终由 _resolve_segment() 从 seller 通过 SELLER_TO_BUYER 推导，
    不由调用方指定。

    output_format / output_dir / on_conflict 仅对 generate() 路径有意义；
    preview_from_snapshot() 忽略这些字段。
    """

    base_file: str
    po_no: str
    documents: tuple[DocumentType, ...]
    seller: str | None = None
    invoice_no: str | None = None
    output_format: Literal["xlsx", "zip", "pdf"] = "xlsx"
    output_dir: str = "outputs"
    on_conflict: Literal["overwrite", "rename", "abort"] = "overwrite"


# 装配结果状态（产品方案 §11.1）
ResultStatus = Literal["success", "error", "needs_input"]


@dataclass(frozen=True)
class GenerationResult:
    """装配流水线的统一返回结果。

    `status == "success"` 时 `files` 与 `output_file` 有值；
    `status == "error"` 时 `errors` 非空；
    `status == "needs_input"` 时 `missing_inputs` 与 `options` 有值。

    `source_index` 是装配单元格 ↔ base 字段的双向映射（产品方案 §4.4），
    工作台 UI 消费此索引实现双向高亮。
    """

    status: ResultStatus
    summary: dict[str, object] = field(default_factory=dict)
    files: tuple[str, ...] = ()
    output_file: str | None = None
    errors: tuple[ValidationMessage, ...] = ()
    warnings: tuple[ValidationMessage, ...] = ()
    missing_inputs: tuple[str, ...] = ()
    options: dict[str, tuple[dict[str, str], ...]] = field(default_factory=dict)
    source_index: SourceIndex | None = None
