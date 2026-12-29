"""Generator：核心装配流水线。

串联：
  reader → validator → resolver → document_model → renderer → packager

调用方（CLI / 工作台后端）只需要传入 DocumentRequest，得到 GenerationResult。

支持四类单据（PI / PO / Invoice / PL）× 四类主体（GS / EMAX / SK / YM）。

返回值约定（产品方案 §11）：
- status == "error"：阻断错误，errors 非空，不写文件
- status == "needs_input"：信息不足，missing_inputs/options 非空，不写文件
- status == "success"：files / output_file 非空，warnings 可能有
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, cast

from ro_generator.document_model import (
    DocumentModel,
    build_invoice_model,
    build_pi_model,
    build_pl_model,
    build_po_model,
    invoice_no_for_line,
    invoice_no_matches,
)
from ro_generator.errors import InvalidRequestError, RoGeneratorError, WorkbookOpenError
from ro_generator.invoice_inspection import (
    CODE_INVOICE_GROUP_NOT_FOUND,
    resolve_invoice_group_from_snapshot,
)
from ro_generator.models import (
    DocumentRequest,
    DocumentType,
    GenerationResult,
    OrderLine,
    ValidationMessage,
)
from ro_generator.packager import (
    build_document_filename,
    build_invoice_group_document_filename,
    build_invoice_group_zip_filename,
    build_invoice_pl_filename,
    build_zip_filename,
    package_zip,
    resolve_output_path,
)
from ro_generator.pdf_convert import convert_to_pdf
from ro_generator.pdf_stamp import apply_seller_stamp
from ro_generator.profiles import (
    GenerationContext,
    current_profile,
    current_rules,
    default_profile_registry,
    profile_scope,
)
from ro_generator.profiles.base import DocumentVariant
from ro_generator.renderer import render_document, render_document_bundle
from ro_generator.resolver import resolve_po_lines, resolve_po_rows
from ro_generator.schema import (
    SELLERS,
)
from ro_generator.seller_filter import (
    ENTITIES_WITHOUT_PO,
    SK_YM_FACTORY_SELLERS,
    filter_lines_for_seller,
    has_factory_categories,
    prefilter_raw_rows,
    raw_row_filter_for_request,
)
from ro_generator.source_index import SourceIndex
from ro_generator.template_mapping import TemplateMapping, load_template_mapping
from ro_generator.validator import validate_workbook_structure
from ro_generator.workbook_reader import WorkbookReader

if TYPE_CHECKING:
    from ro_generator.document_preview import DocumentPreview
    from ro_generator.workbook_snapshot import WorkbookSnapshot


def _finalize_as_pdf(
    xlsx_path: Path,
    *,
    seller: str = "",
    document_types: tuple[str, ...] = (),
) -> Path:
    """把已渲染的 .xlsx 用 LibreOffice 转成 .pdf，并删除中间 .xlsx，返回 pdf 路径。

    PDF 导出走"先渲染 xlsx 模板、再无头转换"路径以保证纸面 = Excel 模板。
    转换失败（含未装 LibreOffice）由 convert_to_pdf 抛 RoGeneratorError，
    调用方（generate / export_invoice_group_from_snapshot）负责转成阻断错误结果。
    Invoice/PL 在转换成功后叠主体印章；缺章文件不阻断导出。
    """
    try:
        pdf_path = convert_to_pdf(xlsx_path)
    finally:
        with suppress(OSError):
            xlsx_path.unlink()
    apply_seller_stamp(pdf_path, seller=seller, document_types=document_types)
    return pdf_path


# —————————————————————————————————————
# 校验消息 code
# —————————————————————————————————————


@dataclass(frozen=True)
class BuildDocumentResult:
    """单文档模型构建结果。model 为 None 时表示阻断错误。"""

    model: DocumentModel | None
    mapping: TemplateMapping | None
    messages: tuple[ValidationMessage, ...]


@dataclass(frozen=True)
class PreviewResult:
    """预览结果。不包含 output_file，不经过 Excel renderer。"""

    status: str  # success | error | needs_input
    preview: DocumentPreview | None = None
    errors: tuple[ValidationMessage, ...] = ()
    warnings: tuple[ValidationMessage, ...] = ()
    missing_inputs: tuple[str, ...] = ()
    options: Mapping[str, object] = field(default_factory=dict)
    previews: tuple[DocumentPreview, ...] = ()


CODE_UNSUPPORTED_DOCUMENT: Final = "UNSUPPORTED_DOCUMENT_TYPE"
CODE_UNSUPPORTED_SEGMENT: Final = "UNSUPPORTED_CHAIN_SEGMENT"
CODE_MAPPING_NOT_FOUND: Final = "MAPPING_NOT_FOUND"
CODE_PI_NO_MISSING: Final = "PI_NO_MISSING"
CODE_NO_LINES_FOR_SELLER: Final = "NO_LINES_FOR_SELLER"
CODE_INVOICE_GROUP_SELLER_UNAVAILABLE: Final = "INVOICE_GROUP_SELLER_UNAVAILABLE"

INPUT_SELLER: Final = "seller"
INPUT_BUYER: Final = "buyer"
INPUT_INVOICE_NO: Final = "invoice_no"


def _active_sellers() -> tuple[str, ...]:
    profile = current_profile()
    return profile.capabilities.sellers if profile is not None else SELLERS


def _context_for_request(
    request: DocumentRequest,
    context: GenerationContext | None,
) -> GenerationContext:
    if context is None:
        return GenerationContext(
            profile=default_profile_registry().default,
            base_file=Path(request.base_file),
        )
    request_path = Path(request.base_file).expanduser().resolve()
    if request_path != context.base_path.expanduser().resolve():
        raise InvalidRequestError("GenerationContext.base_file 与 DocumentRequest.base_file 不一致")
    return context


# —————————————————————————————————————
# 内置 mapping 注册表（由默认 Profile 声明资产位置）
# —————————————————————————————————————


def builtin_mapping_path(seller: str, document: str) -> Path | None:
    profile = current_profile() or default_profile_registry().default
    candidate = profile.mapping_path(seller, document)
    if candidate is None:
        return None
    return candidate if candidate.exists() else None


# —————————————————————————————————————
# 主入口
# —————————————————————————————————————


def generate(
    request: DocumentRequest,
    *,
    context: GenerationContext | None = None,
) -> GenerationResult:
    try:
        active_context = _context_for_request(request, context)
        with profile_scope(active_context.profile):
            return _generate(request, context=active_context)
    except WorkbookOpenError as exc:
        return _error_result(
            ValidationMessage(kind="blocking_error", code=exc.code, message=exc.message)
        )
    except RoGeneratorError as exc:
        return _error_result(
            ValidationMessage(kind="blocking_error", code=exc.code, message=exc.message)
        )


def preview(
    request: DocumentRequest,
    *,
    context: GenerationContext | None = None,
) -> PreviewResult:
    """生成预览数据，不写 Excel。复用与 generate() 相同的 resolver 和 DocumentModel 构建路径。

    只处理单文档。不调用 render_document()。
    """
    try:
        active_context = _context_for_request(request, context)
        with profile_scope(active_context.profile):
            return _preview(request, context=active_context)
    except WorkbookOpenError as exc:
        return PreviewResult(
            status="error",
            errors=(ValidationMessage(kind="blocking_error", code=exc.code, message=exc.message),),
        )
    except RoGeneratorError as exc:
        return PreviewResult(
            status="error",
            errors=(ValidationMessage(kind="blocking_error", code=exc.code, message=exc.message),),
        )


def _preview(request: DocumentRequest, *, context: GenerationContext) -> PreviewResult:
    """通过构建 snapshot 后委托 preview_from_snapshot 实现预览。

    与直接读 Excel 的旧路径行为等价，但复用 snapshot 缓存并消除重复逻辑。
    """
    from ro_generator.workbook_snapshot import build_workbook_snapshot

    # Struct validation via WorkbookReader before building snapshot
    with WorkbookReader(request.base_file, schema=context.schema) as reader:
        struct_messages = validate_workbook_structure(reader, schema=context.schema)
        if struct_messages:
            return PreviewResult(status="error", errors=struct_messages)

    try:
        snapshot = build_workbook_snapshot(request.base_file, context=context)
    except Exception as exc:
        msg = str(exc)
        code = getattr(exc, "code", "WORKBOOK_OPEN_ERROR")
        return PreviewResult(
            status="error",
            errors=(ValidationMessage(kind="blocking_error", code=code, message=msg),),
        )

    return preview_from_snapshot(snapshot, request)


def preview_from_snapshot(
    snapshot: WorkbookSnapshot,
    request: DocumentRequest,
    *,
    context: GenerationContext | None = None,
) -> PreviewResult:
    """基于缓存的 WorkbookSnapshot 生成预览，不读 Excel。

    与 preview() 的区别：绕过 WorkbookReader，直接从 snapshot 获取 PO 行和产品索引。
    seller / buyer 推断、invoice_no 校验、DocumentModel 构建与 preview() 相同。
    """
    if context is not None:
        with profile_scope(context.profile):
            return _preview_from_snapshot(snapshot, request)
    return _preview_from_snapshot(snapshot, request)


def _preview_from_snapshot(
    snapshot: WorkbookSnapshot,
    request: DocumentRequest,
) -> PreviewResult:
    from ro_generator.document_preview import build_preview

    documents: tuple[DocumentType, ...] = cast(
        tuple[DocumentType, ...], tuple(d.upper() for d in request.documents)
    )
    if not documents:
        return PreviewResult(
            status="error",
            errors=(
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_UNSUPPORTED_DOCUMENT,
                    message="documents 不能为空",
                ),
            ),
        )
    doc_type: DocumentType = documents[0]

    # 从 snapshot 获取 PO 行和产品索引
    rows = snapshot.po_rows_for_po(request.po_no)
    if not rows:
        return PreviewResult(
            status="error",
            errors=(
                ValidationMessage(
                    kind="blocking_error",
                    code="PO_NOT_FOUND",
                    message=f"PO 号 {request.po_no!r} 在 PO record 中不存在",
                ),
            ),
        )
    rows = prefilter_raw_rows(rows, seller=request.seller, documents=documents)
    if not rows:
        return PreviewResult(
            status="error",
            errors=(
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_NO_LINES_FOR_SELLER,
                    message=f"PO {request.po_no!r} 中没有属于 {request.seller} 主体的 CATEGORY 行",
                ),
            ),
        )

    # 解析订单行
    resolve_result = resolve_po_rows(
        rows,
        snapshot.product_index,
        po_no=request.po_no,
        customer_po_rows=snapshot.customer_po_rows_for_po(request.po_no),
        price_book=snapshot.price_book,
    )
    blocking = tuple(m for m in resolve_result.messages if m.kind == "blocking_error")
    warnings_resolver = tuple(m for m in resolve_result.messages if m.kind == "warning")
    if blocking:
        return PreviewResult(status="error", errors=blocking, warnings=warnings_resolver)

    lines = resolve_result.lines
    if not lines:
        return PreviewResult(
            status="error",
            errors=(
                ValidationMessage(
                    kind="blocking_error",
                    code="NO_LINES_RESOLVED",
                    message=f"PO {request.po_no} 没有可装配的订单行",
                ),
            ),
        )

    # 推断 seller / buyer
    seller, buyer, segment_messages = _resolve_segment(request, lines)
    if seller is None or buyer is None:
        blocking = tuple(m for m in segment_messages if m.kind == "blocking_error")
        if blocking:
            return PreviewResult(status="error", errors=blocking, warnings=warnings_resolver)
        options: dict[str, tuple[dict[str, str], ...]] = {}
        options[INPUT_SELLER] = tuple({"value": s, "label": s} for s in _active_sellers())
        return PreviewResult(
            status="needs_input",
            missing_inputs=(INPUT_SELLER,),
            options=options,
            warnings=warnings_resolver,
        )

    # Invoice/PL 需要 INV#
    invoice_no = request.invoice_no
    if doc_type in ("INVOICE", "PL", "CI", "RO_PL"):
        distinct_invs = _collect_distinct_invoice_nos(
            lines,
            seller=seller,
            document_type=doc_type,
        )
        if len(distinct_invs) > 1 and invoice_no is None:
            return PreviewResult(
                status="needs_input",
                missing_inputs=(INPUT_INVOICE_NO,),
                options={"invoice_no": distinct_invs},
                warnings=warnings_resolver,
            )
        if invoice_no is not None and not _invoice_no_exists(
            lines,
            invoice_no,
            seller=seller,
            document_type=doc_type,
        ):
            return PreviewResult(
                status="error",
                errors=(
                    ValidationMessage(
                        kind="blocking_error",
                        code="INVOICE_NO_NOT_FOUND",
                        message=f"指定的 INVOICE# {invoice_no!r} 在 PO {request.po_no} 中不存在",
                    ),
                ),
            )
        if len(distinct_invs) == 1 and invoice_no is None:
            invoice_no = distinct_invs[0]["value"]

    variants = current_rules().document_variants(doc_type, seller, lines)
    previews = []
    errors: list[ValidationMessage] = []
    all_warnings = list(warnings_resolver)
    for variant in variants or (None,):
        build = build_document_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=request.po_no,
            invoice_no=invoice_no,
            doc_type=doc_type,
            variant=variant,
        )
        errors.extend(m for m in build.messages if m.kind == "blocking_error")
        all_warnings.extend(m for m in build.messages if m.kind == "warning")
        if build.model is not None:
            item = build_preview(build)
            previews.append(replace(item, title=variant.label) if variant else item)
    return PreviewResult(
        status="error" if errors else "success",
        preview=previews[0] if previews else None,
        previews=tuple(previews) if variants else (),
        errors=tuple(errors),
        warnings=tuple(all_warnings),
    )


def preview_invoice_group_from_snapshot(
    snapshot: WorkbookSnapshot,
    invoice_group_key: str,
    *,
    seller: str,
    document: str,
    context: GenerationContext | None = None,
) -> PreviewResult:
    """Preview one Invoice/PL document for a cross-PO invoice group."""
    if context is not None:
        with profile_scope(context.profile):
            return _preview_invoice_group_from_snapshot(
                snapshot,
                invoice_group_key,
                seller=seller,
                document=document,
            )
    return _preview_invoice_group_from_snapshot(
        snapshot,
        invoice_group_key,
        seller=seller,
        document=document,
    )


def _preview_invoice_group_from_snapshot(
    snapshot: WorkbookSnapshot,
    invoice_group_key: str,
    *,
    seller: str,
    document: str,
) -> PreviewResult:
    from ro_generator.document_preview import build_preview

    doc_type = document.upper()
    if doc_type not in {"INVOICE", "PL", "CI", "RO_PL"}:
        return _invoice_group_preview_error(
            CODE_UNSUPPORTED_DOCUMENT,
            f"Invoice 视角不支持单据类型 {document!r}",
        )
    resolution = resolve_invoice_group_from_snapshot(snapshot, invoice_group_key)
    if resolution.summary is None:
        return _invoice_group_preview_error(
            CODE_INVOICE_GROUP_NOT_FOUND,
            f"票据组 {invoice_group_key!r} 不存在",
        )
    summary = resolution.summary
    invoice_no = summary.seller_invoice_numbers.get(seller)
    buyer = current_rules().buyer_for(seller)
    if invoice_no is None or buyer is None:
        return _invoice_group_preview_error(
            CODE_INVOICE_GROUP_SELLER_UNAVAILABLE,
            f"票据组 {summary.display_invoice_no!r} 在 {seller} 主体下没有可装配数据",
        )

    if resolution.blocking_errors:
        return PreviewResult(
            status="error",
            errors=resolution.blocking_errors,
            warnings=resolution.warnings,
        )

    po_display = ", ".join(summary.po_nos)
    variants = current_rules().document_variants(doc_type, seller, resolution.lines)
    previews = []
    errors: list[ValidationMessage] = []
    all_warnings = list(resolution.warnings)
    for variant in variants or (None,):
        build = build_document_model(
            resolution.lines,
            seller=seller,
            buyer=buyer,
            po_no=po_display,
            invoice_no=invoice_no,
            doc_type=cast(DocumentType, doc_type),
            variant=variant,
        )
        errors.extend(message for message in build.messages if message.kind == "blocking_error")
        all_warnings.extend(message for message in build.messages if message.kind == "warning")
        if build.model is not None:
            item = build_preview(build)
            previews.append(replace(item, title=variant.label) if variant else item)
    return PreviewResult(
        status="error" if errors or not previews else "success",
        preview=previews[0] if previews else None,
        previews=tuple(previews) if variants else (),
        errors=tuple(errors),
        warnings=tuple(all_warnings),
    )


def export_invoice_group_from_snapshot(
    snapshot: WorkbookSnapshot,
    invoice_group_key: str,
    *,
    seller: str,
    documents: tuple[str, ...],
    output_dir: str,
    output_format: Literal["xlsx", "pdf"] = "xlsx",
    context: GenerationContext | None = None,
) -> GenerationResult:
    """Render Invoice/PL documents for one cross-PO invoice group."""
    if context is not None:
        with profile_scope(context.profile):
            return _export_invoice_group_from_snapshot(
                snapshot,
                invoice_group_key,
                seller=seller,
                documents=documents,
                output_dir=output_dir,
                output_format=output_format,
            )
    return _export_invoice_group_from_snapshot(
        snapshot,
        invoice_group_key,
        seller=seller,
        documents=documents,
        output_dir=output_dir,
        output_format=output_format,
    )


def _export_invoice_group_from_snapshot(
    snapshot: WorkbookSnapshot,
    invoice_group_key: str,
    *,
    seller: str,
    documents: tuple[str, ...],
    output_dir: str,
    output_format: Literal["xlsx", "pdf"] = "xlsx",
) -> GenerationResult:
    normalized_documents = tuple(document.upper() for document in documents)
    if not normalized_documents or any(
        document not in {"INVOICE", "PL", "CI", "RO_PL"} for document in normalized_documents
    ):
        return _error_result(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_UNSUPPORTED_DOCUMENT,
                message="Invoice 视角只能导出 INVOICE 或 PL",
            )
        )

    resolution = resolve_invoice_group_from_snapshot(snapshot, invoice_group_key)
    if resolution.summary is None:
        return _error_result(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_INVOICE_GROUP_NOT_FOUND,
                message=f"票据组 {invoice_group_key!r} 不存在",
            )
        )
    summary = resolution.summary
    invoice_no = summary.seller_invoice_numbers.get(seller)
    buyer = current_rules().buyer_for(seller)
    if invoice_no is None or buyer is None:
        return _error_result(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_INVOICE_GROUP_SELLER_UNAVAILABLE,
                message=f"票据组 {summary.display_invoice_no!r} 在 {seller} 主体下没有可装配数据",
            )
        )

    if resolution.blocking_errors:
        return GenerationResult(
            status="error",
            errors=resolution.blocking_errors,
            warnings=resolution.warnings,
        )

    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    po_display = ", ".join(summary.po_nos)
    jobs: list[tuple[str, DocumentVariant | None, BuildDocumentResult]] = []
    warnings = list(resolution.warnings)
    for document in normalized_documents:
        doc_variants = current_rules().document_variants(document, seller, resolution.lines)
        for variant in doc_variants or (None,):
            build = build_document_model(
                resolution.lines,
                seller=seller,
                buyer=buyer,
                po_no=po_display,
                invoice_no=invoice_no,
                doc_type=cast(DocumentType, document),
                variant=variant,
            )
            blocking = tuple(
                message for message in build.messages if message.kind == "blocking_error"
            )
            warnings.extend(message for message in build.messages if message.kind == "warning")
            if build.model is None or build.mapping is None:
                return GenerationResult(
                    status="error",
                    errors=blocking,
                    warnings=tuple(warnings),
                )
            jobs.append((document, variant, build))

    # PDF 导出先渲染 xlsx 模板、再由 LibreOffice 无头转换，故渲染目标始终是 .xlsx。
    # 本入口不经过 generate() 的顶层异常兜底，需自行把转换异常转成阻断错误结果。
    is_pdf = output_format == "pdf"
    rendered_paths: list[Path] = []
    filenames: list[str] = []

    try:
        has_variants = any(variant is not None for _, variant, _ in jobs)
        if (
            not has_variants
            and set(normalized_documents) in ({"INVOICE", "PL"}, {"CI", "RO_PL"})
            and _builds_share_template([build for _, _, build in jobs])
        ):
            combined_label: Literal["INVOICE_PL", "CI_PL"] = (
                "CI_PL" if set(normalized_documents) == {"CI", "RO_PL"} else "INVOICE_PL"
            )
            xlsx_name = build_invoice_group_document_filename(
                seller=seller,
                document_type=combined_label,
                invoice_no=invoice_no,
                extension="xlsx",
            )
            output_path = resolve_output_path(output_root, xlsx_name)
            bundle_items = tuple(
                (build.model, build.mapping)
                for _, _, build in jobs
                if build.model is not None and build.mapping is not None
            )
            rendered_xlsx = render_document_bundle(bundle_items, output_path)
            final_path = (
                _finalize_as_pdf(
                    Path(rendered_xlsx.output_path),
                    seller=seller,
                    document_types=tuple(normalized_documents),
                )
                if is_pdf
                else Path(rendered_xlsx.output_path)
            )
            rendered_paths.append(final_path)
            filenames.append(final_path.name)
        else:
            # 按 (variant_key, template_path) 分组，共享同一模板的 INVOICE+PL 合并为双 Sheet。
            grouped_jobs: dict[
                tuple[str | None, Path],
                list[tuple[str, DocumentVariant | None, BuildDocumentResult]],
            ] = {}
            group_order: list[tuple[str | None, Path]] = []
            for document, variant, build in jobs:
                assert build.mapping is not None
                key = (variant.key if variant is not None else None, build.mapping.template_path)
                if key not in grouped_jobs:
                    grouped_jobs[key] = []
                    group_order.append(key)
                grouped_jobs[key].append((document, variant, build))

            for key in group_order:
                group = grouped_jobs[key]
                variant_key, _ = key
                group_docs = tuple(doc for doc, _, _ in group)
                if len(group) > 1 and set(group_docs) in ({"INVOICE", "PL"}, {"CI", "RO_PL"}):
                    combined_label = "CI_PL" if set(group_docs) == {"CI", "RO_PL"} else "INVOICE_PL"
                    xlsx_name = build_invoice_group_document_filename(
                        seller=seller,
                        document_type=combined_label,
                        invoice_no=invoice_no,
                        extension="xlsx",
                    )
                    if variant_key:
                        xlsx_name = f"{Path(xlsx_name).stem}_{variant_key}.xlsx"
                    output_path = resolve_output_path(output_root, xlsx_name)
                    bundle_items = tuple(
                        (build.model, build.mapping)
                        for _, _, build in group
                        if build.model is not None and build.mapping is not None
                    )
                    rendered_xlsx = render_document_bundle(bundle_items, output_path)
                    final_path = (
                        _finalize_as_pdf(
                            Path(rendered_xlsx.output_path),
                            seller=seller,
                            document_types=group_docs,
                        )
                        if is_pdf
                        else Path(rendered_xlsx.output_path)
                    )
                    rendered_paths.append(final_path)
                    filenames.append(final_path.name)
                else:
                    for document, variant, build in group:
                        xlsx_name = build_invoice_group_document_filename(
                            seller=seller,
                            document_type=cast(Literal["INVOICE", "PL", "CI", "RO_PL"], document),
                            invoice_no=invoice_no,
                            extension="xlsx",
                        )
                        if variant is not None:
                            xlsx_name = f"{Path(xlsx_name).stem}_{variant.key}.xlsx"
                        output_path = resolve_output_path(output_root, xlsx_name)
                        assert build.model is not None and build.mapping is not None
                        rendered_xlsx = render_document(build.model, build.mapping, output_path)
                        final_path = (
                            _finalize_as_pdf(
                                Path(rendered_xlsx.output_path),
                                seller=seller,
                                document_types=(document,),
                            )
                            if is_pdf
                            else Path(rendered_xlsx.output_path)
                        )
                        rendered_paths.append(final_path)
                        filenames.append(final_path.name)
    except RoGeneratorError as exc:
        return _error_result(
            ValidationMessage(kind="blocking_error", code=exc.code, message=exc.message)
        )

    if len(rendered_paths) == 1:
        return GenerationResult(
            status="success",
            summary={
                "invoice_group_key": invoice_group_key,
                "display_invoice_no": summary.display_invoice_no,
                "po_nos": list(summary.po_nos),
                "seller": seller,
            },
            files=tuple(filenames),
            output_file=str(rendered_paths[0]),
            warnings=tuple(warnings),
        )

    zip_path = package_zip(
        files=tuple(rendered_paths),
        output_dir=output_root,
        zip_name=build_invoice_group_zip_filename(invoice_no=invoice_no),
    )
    return GenerationResult(
        status="success",
        summary={
            "invoice_group_key": invoice_group_key,
            "display_invoice_no": summary.display_invoice_no,
            "po_nos": list(summary.po_nos),
            "seller": seller,
        },
        files=tuple(filenames),
        output_file=str(zip_path),
        warnings=tuple(warnings),
    )


def _invoice_group_preview_error(code: str, message: str) -> PreviewResult:
    return PreviewResult(
        status="error",
        errors=(ValidationMessage(kind="blocking_error", code=code, message=message),),
    )


def _generate(request: DocumentRequest, *, context: GenerationContext) -> GenerationResult:
    documents: tuple[DocumentType, ...] = cast(
        tuple[DocumentType, ...], tuple(d.upper() for d in request.documents)
    )
    if not documents:
        return _error_result(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_UNSUPPORTED_DOCUMENT,
                message="documents 不能为空",
            )
        )

    with WorkbookReader(request.base_file, schema=context.schema) as reader:
        struct_messages = validate_workbook_structure(reader, schema=context.schema)
        if struct_messages:
            return GenerationResult(status="error", errors=struct_messages)
        if current_rules().include_customer_po_only_orders:
            from ro_generator.workbook_snapshot import build_workbook_snapshot

            snapshot = build_workbook_snapshot(request.base_file, context=context)
            rows = prefilter_raw_rows(
                snapshot.po_rows_for_po(request.po_no),
                seller=request.seller,
                documents=documents,
            )
            resolve_result = resolve_po_rows(
                rows,
                snapshot.product_index,
                po_no=request.po_no,
                customer_po_rows=snapshot.customer_po_rows_for_po(request.po_no),
                price_book=snapshot.price_book,
            )
        else:
            resolve_result = resolve_po_lines(
                reader,
                request.po_no,
                row_filter=raw_row_filter_for_request(seller=request.seller, documents=documents),
                profile=context.profile,
            )

    blocking = tuple(m for m in resolve_result.messages if m.kind == "blocking_error")
    warnings_resolver = tuple(m for m in resolve_result.messages if m.kind == "warning")
    if blocking:
        return GenerationResult(status="error", errors=blocking, warnings=warnings_resolver)

    lines = resolve_result.lines
    if not lines:
        return _error_result(
            ValidationMessage(
                kind="blocking_error",
                code="NO_LINES_RESOLVED",
                message=f"PO {request.po_no} 没有可装配的订单行",
            )
        )

    # 推断 seller / buyer
    seller, buyer, segment_messages = _resolve_segment(request, lines)
    if seller is None or buyer is None:
        blocking = tuple(m for m in segment_messages if m.kind == "blocking_error")
        if blocking:
            return GenerationResult(status="error", errors=blocking, warnings=warnings_resolver)
        return _needs_input(segment_messages, [INPUT_SELLER, INPUT_BUYER], lines)

    # Invoice/PL 需要 INV# — 如果多行有不同 INV#，要求用户选择
    invoice_no = request.invoice_no
    invoiced_docs = [d for d in documents if d in ("INVOICE", "PL", "CI", "RO_PL")]
    if invoiced_docs:
        if "INVOICE" in invoiced_docs:
            invoice_context_doc = "INVOICE"
        elif "CI" in invoiced_docs:
            invoice_context_doc = "CI"
        elif "PL" in invoiced_docs:
            invoice_context_doc = "PL"
        else:
            invoice_context_doc = "RO_PL"
        distinct_invs = _collect_distinct_invoice_nos(
            lines,
            seller=seller,
            document_type=invoice_context_doc,
        )
        if len(distinct_invs) > 1 and invoice_no is None:
            return GenerationResult(
                status="needs_input",
                missing_inputs=(INPUT_INVOICE_NO,),
                options={"invoice_no": distinct_invs},
                warnings=warnings_resolver,
            )
        if invoice_no is not None and not _invoice_no_exists(
            lines,
            invoice_no,
            seller=seller,
            document_type=invoice_context_doc,
        ):
            return _error_result(
                ValidationMessage(
                    kind="blocking_error",
                    code="INVOICE_NO_NOT_FOUND",
                    message=f"指定的 INVOICE# {invoice_no!r} 在 PO {request.po_no} 中不存在",
                )
            )
        if len(distinct_invs) == 1 and invoice_no is None:
            invoice_no = distinct_invs[0]["value"]

    # 逐个装配单据。SK/YM 请求按已选主体过滤 PO record CATEGORY 行。
    rendered_files: list[tuple[str, Path]] = []
    all_warnings = list(warnings_resolver)
    source_indices: list[SourceIndex] = []
    last_summary: dict[str, object] = {}

    generation_plan = _build_generation_plan(seller, buyer, lines)
    for active_seller, active_buyer, active_lines in generation_plan:
        combine_invoice_pl = _should_combine_invoice_pl(active_seller, documents)
        single_documents = tuple(
            doc_type
            for doc_type in documents
            if not (combine_invoice_pl and doc_type in ("INVOICE", "PL", "CI", "RO_PL"))
        )

        document_jobs = tuple(
            (doc_type, variant)
            for doc_type in single_documents
            for variant in current_rules().document_variants(doc_type, active_seller, active_lines)
            or (None,)
        )
        for doc_type, variant in document_jobs:
            doc_result = _generate_one(
                active_lines,
                seller=active_seller,
                buyer=active_buyer,
                po_no=request.po_no,
                invoice_no=invoice_no,
                doc_type=doc_type,
                request=request,
                variant=variant,
            )
            if doc_result.status == "error":
                return GenerationResult(
                    status="error",
                    errors=doc_result.errors,
                    warnings=tuple(all_warnings) + doc_result.warnings,
                )
            if doc_result.files and doc_result.output_file:
                rendered_files.append((doc_result.files[0], Path(doc_result.output_file)))
            if isinstance(doc_result.source_index, SourceIndex):
                source_indices.append(doc_result.source_index)
            all_warnings.extend(doc_result.warnings)
            last_summary = doc_result.summary

        if combine_invoice_pl:
            bundle_result = _generate_invoice_pl_bundle(
                active_lines,
                seller=active_seller,
                buyer=active_buyer,
                po_no=request.po_no,
                invoice_no=invoice_no,
                request=request,
            )
            if bundle_result.status == "error":
                return GenerationResult(
                    status="error",
                    errors=bundle_result.errors,
                    warnings=tuple(all_warnings) + bundle_result.warnings,
                )
            if bundle_result.files and bundle_result.output_file:
                rendered_files.append((bundle_result.files[0], Path(bundle_result.output_file)))
            if isinstance(bundle_result.source_index, SourceIndex):
                source_indices.append(bundle_result.source_index)
            all_warnings.extend(bundle_result.warnings)
            last_summary = bundle_result.summary

    all_warnings_t = tuple(all_warnings)
    if request.output_format == "zip" or (
        len(rendered_files) > 1
        and any(current_rules().document_variants(doc, seller, lines) for doc in documents)
    ):
        zip_name = build_zip_filename(
            po_no=request.po_no,
            invoice_no=invoice_no,
            customer=context.profile.profile_id,
        )
        zip_path = package_zip(
            files=tuple(p for _, p in rendered_files),
            output_dir=request.output_dir,
            zip_name=zip_name,
            on_conflict=request.on_conflict,
        )
        filenames = tuple(fn for fn, _ in rendered_files)
        return GenerationResult(
            status="success",
            summary=_build_summary(request, seller, buyer, lines, documents, invoice_no=invoice_no),
            files=filenames,
            output_file=str(zip_path),
            warnings=all_warnings_t,
        )

    if len(rendered_files) == 1:
        filename, path = rendered_files[0]
        return GenerationResult(
            status="success",
            summary=_build_summary(
                request, seller, buyer, lines, documents, invoice_no=invoice_no, extra=last_summary
            ),
            files=(filename,),
            output_file=str(path),
            warnings=all_warnings_t,
            source_index=source_indices[0] if source_indices else None,
        )

    filenames = tuple(fn for fn, _ in rendered_files)
    return GenerationResult(
        status="success",
        summary=_build_summary(request, seller, buyer, lines, documents, invoice_no=invoice_no),
        files=filenames,
        output_file=str(Path(request.output_dir).resolve()),
        warnings=all_warnings_t,
    )


# —————————————————————————————————————
# 单文档模型构建（export 和 preview 共用）
# —————————————————————————————————————


def build_document_model(
    lines: tuple[OrderLine, ...],
    *,
    seller: str,
    buyer: str,
    po_no: str,
    invoice_no: str | None,
    doc_type: DocumentType,
    variant: DocumentVariant | None = None,
) -> BuildDocumentResult:
    """构建单个单据的 DocumentModel。

    export 和 preview 共用此函数，避免第二套 seller/buyer/invoice_no/PI 编号判断。

    返回 (model, mapping, messages)。model 为 None 时表示阻断错误。
    """
    if doc_type == "PO" and seller in ENTITIES_WITHOUT_PO:
        return BuildDocumentResult(
            model=None,
            mapping=None,
            messages=(
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_MAPPING_NOT_FOUND,
                    message=f"{seller} 主体不提供 PO 模板",
                ),
            ),
        )

    lines = filter_lines_for_seller(lines, seller)
    if variant is not None:
        lines = filter_lines_for_seller(lines, variant.price_seller)
    if not lines:
        return BuildDocumentResult(
            model=None,
            mapping=None,
            messages=(
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_NO_LINES_FOR_SELLER,
                    message=f"PO {po_no} 中没有属于 {seller} 主体的 CATEGORY 行",
                ),
            ),
        )

    mapping = _load_mapping(seller, variant.mapping_document if variant else doc_type)
    if mapping is None:
        return BuildDocumentResult(
            model=None,
            mapping=None,
            messages=(
                ValidationMessage(
                    kind="blocking_error",
                    code=CODE_MAPPING_NOT_FOUND,
                    message=f"找不到 (seller={seller!r}, document={doc_type}) 对应的模板 mapping",
                ),
            ),
        )

    if doc_type == "PI":
        pi_no, missing_pi_field = current_rules().pi_no_for_lines(lines, seller, po_no)
        if pi_no is None:
            return _missing_pi_no_result(
                seller=seller,
                field=missing_pi_field or "PI NO.",
                lines=lines,
            )
        build_result = build_pi_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            pi_no=pi_no,
            price_seller=variant.price_seller if variant else None,
        )
    elif doc_type == "PO":
        build_result = build_po_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            price_seller=variant.price_seller if variant else None,
        )
    elif doc_type == "PL":
        build_result = build_pl_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            invoice_no=invoice_no,
            price_seller=variant.price_seller if variant else None,
        )
    elif doc_type == "CI":
        build_result = build_invoice_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            invoice_no=invoice_no,
            price_seller=variant.price_seller if variant else None,
        )
    elif doc_type == "RO_PL":
        build_result = build_pl_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            invoice_no=invoice_no,
            price_seller=variant.price_seller if variant else None,
        )
    else:
        build_result = build_invoice_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            invoice_no=invoice_no,
            price_seller=variant.price_seller if variant else None,
        )

    return BuildDocumentResult(
        model=build_result.model,
        mapping=mapping,
        messages=build_result.messages,
    )


# —————————————————————————————————————
# 单文档装配（export 用）
# —————————————————————————————————————


def _generate_one(
    lines: tuple[OrderLine, ...],
    *,
    seller: str,
    buyer: str,
    po_no: str,
    invoice_no: str | None,
    doc_type: DocumentType,
    request: DocumentRequest,
    variant: DocumentVariant | None = None,
) -> GenerationResult:
    build = build_document_model(
        lines,
        seller=seller,
        buyer=buyer,
        po_no=po_no,
        invoice_no=invoice_no,
        doc_type=doc_type,
        variant=variant,
    )
    blocking = tuple(m for m in build.messages if m.kind == "blocking_error")
    doc_warnings = tuple(m for m in build.messages if m.kind == "warning")
    if build.model is None or build.mapping is None:
        return GenerationResult(status="error", errors=blocking, warnings=doc_warnings)

    # PDF 导出先渲染 xlsx 模板，再由 LibreOffice 无头转换，故渲染目标始终是 .xlsx。
    filename = build_document_filename(
        seller=seller,
        document_type=doc_type,
        po_no=po_no,
        invoice_no=invoice_no,
        extension="xlsx",
    )
    if variant is not None:
        filename = f"{Path(filename).stem}_{variant.key}.xlsx"
    output_path = resolve_output_path(
        request.output_dir,
        filename,
        on_conflict=request.on_conflict,
    )

    render_result = render_document(build.model, build.mapping, output_path)

    if request.output_format == "pdf":
        pdf_path = _finalize_as_pdf(
            Path(render_result.output_path),
            seller=seller,
            document_types=(doc_type,),
        )
        return GenerationResult(
            status="success",
            files=(pdf_path.name,),
            output_file=str(pdf_path),
            warnings=doc_warnings,
        )

    return GenerationResult(
        status="success",
        files=(filename,),
        output_file=str(render_result.output_path),
        warnings=doc_warnings,
        source_index=render_result.source_index,
        summary={
            "table_start_row": build.mapping.lines.start_row,
            "table_label_row": build.mapping.lines.start_row - 1,
            "style": {
                "bold": list(build.mapping.style.bold),
                "underline": list(build.mapping.style.underline),
            },
        },
    )


def _should_combine_invoice_pl(seller: str, documents: tuple[str, ...]) -> bool:
    if "INVOICE" in documents and "PL" in documents:
        pair = ("INVOICE", "PL")
    elif "CI" in documents and "RO_PL" in documents:
        pair = ("CI", "RO_PL")
    else:
        return False

    mappings = tuple(_load_mapping(seller, document) for document in pair)
    return (
        all(mapping is not None for mapping in mappings)
        and len({mapping.template_path for mapping in mappings if mapping is not None}) == 1
    )


def _builds_share_template(builds: Iterable[BuildDocumentResult]) -> bool:
    template_paths = {build.mapping.template_path for build in builds if build.mapping is not None}
    return len(template_paths) == 1


def _build_generation_plan(
    seller: str,
    buyer: str,
    lines: tuple[OrderLine, ...],
) -> tuple[tuple[str, str, tuple[OrderLine, ...]], ...]:
    if seller not in SK_YM_FACTORY_SELLERS or not has_factory_categories(lines):
        return ((seller, buyer, lines),)

    group_lines = filter_lines_for_seller(lines, seller)
    if group_lines:
        resolved_buyer = current_rules().buyer_for(seller)
        return ((seller, resolved_buyer or "", group_lines),)
    return ((seller, buyer, lines),)


def _generate_invoice_pl_bundle(
    lines: tuple[OrderLine, ...],
    *,
    seller: str,
    buyer: str,
    po_no: str,
    invoice_no: str | None,
    request: DocumentRequest,
) -> GenerationResult:
    has_ro = "CI" in request.documents and "RO_PL" in request.documents
    combined_docs = cast(tuple[DocumentType, ...], ("CI", "RO_PL") if has_ro else ("INVOICE", "PL"))
    combined_documents = ["CI", "RO_PL"] if has_ro else ["INVOICE", "PL"]
    builds: list[BuildDocumentResult] = []
    warnings: list[ValidationMessage] = []
    for doc_type in combined_docs:
        build = build_document_model(
            lines,
            seller=seller,
            buyer=buyer,
            po_no=po_no,
            invoice_no=invoice_no,
            doc_type=doc_type,
        )
        blocking = tuple(m for m in build.messages if m.kind == "blocking_error")
        warnings.extend(m for m in build.messages if m.kind == "warning")
        if build.model is None or build.mapping is None:
            return GenerationResult(status="error", errors=blocking, warnings=tuple(warnings))
        builds.append(build)

    # 合并 Invoice+PL 先渲染成单个双 sheet 的 .xlsx，再整体转 PDF（一份多页 PDF）。
    filename = build_invoice_pl_filename(
        seller=seller,
        po_no=po_no,
        invoice_no=invoice_no,
        extension="xlsx",
    )
    output_path = resolve_output_path(
        request.output_dir,
        filename,
        on_conflict=request.on_conflict,
    )

    bundle_items = tuple(
        (build.model, build.mapping)
        for build in builds
        if build.model is not None and build.mapping is not None
    )
    render_result = render_document_bundle(bundle_items, output_path)

    if request.output_format == "pdf":
        pdf_path = _finalize_as_pdf(
            Path(render_result.output_path),
            seller=seller,
            document_types=tuple(combined_documents),
        )
        return GenerationResult(
            status="success",
            files=(pdf_path.name,),
            output_file=str(pdf_path),
            warnings=tuple(warnings),
            summary={"combined_documents": combined_documents},
        )

    return GenerationResult(
        status="success",
        files=(filename,),
        output_file=str(render_result.output_path),
        warnings=tuple(warnings),
        source_index=render_result.source_index,
        summary={
            "combined_documents": combined_documents,
            "sheets": [build.mapping.sheet for build in builds if build.mapping is not None],
        },
    )


def _build_summary(
    request: DocumentRequest,
    seller: str,
    buyer: str,
    lines: tuple[OrderLine, ...],
    documents: tuple[str, ...],
    *,
    invoice_no: str | None = None,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    s: dict[str, object] = {
        "po_no": request.po_no,
        "documents": list(documents),
        "seller": seller,
        "buyer": buyer,
        "line_count": len(lines),
        "invoice_no": invoice_no,
    }
    if extra:
        s.update(extra)
    return s


# —————————————————————————————————————
# Helpers
# —————————————————————————————————————


def _resolve_segment(
    request: DocumentRequest,
    lines: tuple[OrderLine, ...],
) -> tuple[str | None, str | None, tuple[ValidationMessage, ...]]:
    if request.seller:
        sellers = _active_sellers()
        if request.seller not in sellers:
            return (
                None,
                None,
                (
                    ValidationMessage(
                        kind="blocking_error",
                        code=CODE_UNSUPPORTED_SEGMENT,
                        message=f"未知卖方主体 {request.seller!r}，合法值：{sellers}",
                    ),
                ),
            )
        buyer = current_rules().buyer_for(request.seller) or ""
        return request.seller, buyer, ()
    return None, None, ()


def _missing_pi_no_result(
    *,
    seller: str,
    field: str,
    lines: tuple[OrderLine, ...],
) -> BuildDocumentResult:
    row = next((line.source_row for line in lines if line.source_row is not None), None)
    return BuildDocumentResult(
        model=None,
        mapping=None,
        messages=(
            ValidationMessage(
                kind="blocking_error",
                code=CODE_PI_NO_MISSING,
                message=f"{seller} PI 要求填写 PO record 的 {field}，请补齐后再生成",
                sheet="PO record",
                row=row,
                field=field,
            ),
        ),
    )


def _needs_input(
    base_messages: tuple[ValidationMessage, ...],
    inputs: list[str],
    lines: tuple[OrderLine, ...],
) -> GenerationResult:
    options: dict[str, tuple[dict[str, str], ...]] = {}
    if INPUT_SELLER in inputs:
        options[INPUT_SELLER] = tuple({"value": s, "label": s} for s in _active_sellers())
    return GenerationResult(
        status="needs_input",
        missing_inputs=tuple(inputs),
        options=options,
        warnings=base_messages,
    )


def _collect_distinct_invoice_nos(
    lines: tuple[OrderLine, ...],
    *,
    seller: str,
    document_type: str,
) -> tuple[dict[str, str], ...]:
    seen: list[str] = []
    for line in lines:
        inv = invoice_no_for_line(line, seller=seller, document_type=document_type)
        if not inv or inv in seen:
            continue
        seen.append(inv)
    return tuple({"value": inv, "label": inv} for inv in seen)


def _invoice_no_exists(
    lines: tuple[OrderLine, ...],
    invoice_no: str,
    *,
    seller: str,
    document_type: str,
) -> bool:
    return any(
        invoice_no_matches(line, invoice_no, seller=seller, document_type=document_type)
        for line in lines
    )


def _load_mapping(seller: str, document: str) -> TemplateMapping | None:
    path = builtin_mapping_path(seller, document)
    if path is None:
        return None
    return load_template_mapping(path)


def _first_non_empty(values: Iterable[object]) -> str | None:
    for v in values:
        if v:
            return str(v)
    return None


def _error_result(*messages: ValidationMessage) -> GenerationResult:
    return GenerationResult(status="error", errors=messages)


_ = (SourceIndex,)


__all__ = [
    "CODE_MAPPING_NOT_FOUND",
    "CODE_PI_NO_MISSING",
    "CODE_UNSUPPORTED_DOCUMENT",
    "CODE_UNSUPPORTED_SEGMENT",
    "INPUT_BUYER",
    "INPUT_INVOICE_NO",
    "INPUT_SELLER",
    "BuildDocumentResult",
    "PreviewResult",
    "build_document_model",
    "builtin_mapping_path",
    "generate",
    "preview_from_snapshot",
]
