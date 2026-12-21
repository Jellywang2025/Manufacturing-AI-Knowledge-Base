"""仅在已安装冻结组件的隔离 Python 环境中运行。"""

import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from time import perf_counter

try:
    import resource  # pyright: ignore[reportMissingImports]
except ImportError:
    resource = None

LOCKED = {"docling": "2.74.0", "rapidocr": "3.6.0", "onnxruntime": "1.23.2"}
MODELS = {
    "det_model_path": "RapidOcr/onnx/PP-OCRv4/det/ch_PP-OCRv4_det_infer.onnx",
    "cls_model_path": "RapidOcr/onnx/PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_infer.onnx",
    "rec_model_path": "RapidOcr/onnx/PP-OCRv4/rec/ch_PP-OCRv4_rec_infer.onnx",
    "rec_keys_path": "RapidOcr/paddle/PP-OCRv4/rec/ch_PP-OCRv4_rec_infer/ppocr_keys_v1.txt",
    "font_path": "RapidOcr/fonts/FZYTK.TTF",
}
DOCLING = (
    "docling-project--docling-layout-heron/config.json",
    "docling-project--docling-layout-heron/model.safetensors",
    "docling-project--docling-layout-heron/preprocessor_config.json",
    "docling-project--docling-models/model_artifacts/tableformer/accurate/tableformer_accurate.safetensors",
    "docling-project--docling-models/model_artifacts/tableformer/accurate/tm_config.json",
)


def box(bbox, width: float, height: float) -> list[float]:  # pyright: ignore[reportUnknownParameterType]
    value = bbox.to_top_left_origin(height)
    return [
        max(0, min(1, item))
        for item in (
            value.l / width,
            value.t / height,
            value.r / width,
            value.b / height,
        )
    ]


def run(models: Path, work: Path, pages: list[int]) -> int:
    try:
        if any(version(package) != pin for package, pin in LOCKED.items()):
            return 3
    except PackageNotFoundError:
        return 3
    if not all((models / name).is_file() for name in (*MODELS.values(), *DOCLING)):
        return 4

    import torch  # pyright: ignore[reportMissingImports]
    from docling.datamodel.base_models import ConversionStatus, InputFormat  # pyright: ignore[reportMissingImports]
    from docling.datamodel.pipeline_options import (  # pyright: ignore[reportMissingImports]
        AcceleratorDevice,
        AcceleratorOptions,
        PdfPipelineOptions,
        RapidOcrOptions,
        TableFormerMode,
        TableStructureOptions,
    )
    from docling.document_converter import DocumentConverter, ImageFormatOption  # pyright: ignore[reportMissingImports]

    torch.set_num_threads(3)
    torch.set_num_interop_threads(1)
    options = PdfPipelineOptions(
        artifacts_path=models,
        enable_remote_services=False,
        allow_external_plugins=False,
        accelerator_options=AcceleratorOptions(num_threads=3, device=AcceleratorDevice.CPU),
        ocr_options=RapidOcrOptions(
            force_full_page_ocr=True,
            text_score=0.45,
            rapidocr_params={
                "EngineConfig.onnxruntime.intra_op_num_threads": 3,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            },
            **{key: str(models / value) for key, value in MODELS.items()},
        ),
        table_structure_options=TableStructureOptions(mode=TableFormerMode.ACCURATE),
        generate_parsed_pages=True,
        do_table_structure=True,
    )
    converter = DocumentConverter(
        allowed_formats=[InputFormat.IMAGE],
        format_options={InputFormat.IMAGE: ImageFormatOption(pipeline_options=options)},
    )
    for number in pages:
        started = perf_counter()
        result = converter.convert(work / f"{number}.png")
        if result.status != ConversionStatus.SUCCESS or len(result.pages) != 1:
            return 5
        page = result.pages[0]
        if not page.size or page.parsed_page is None:
            return 5
        width, height = page.size.width, page.size.height
        lines = []
        for cell in page.cells:
            rectangle = box(cell.rect.to_bounding_box(), width, height)
            if (
                not cell.text.strip()
                or rectangle[0] >= rectangle[2]
                or rectangle[1] >= rectangle[3]
            ):
                continue
            lines.append(
                {
                    "page_no": number,
                    "text": cell.text.strip()[:8000],
                    "bbox": rectangle,
                    "confidence": cell.confidence,
                }
            )
        tables = [
            {
                "markdown": table.export_to_markdown(result.document),
                "bbox": box(table.prov[0].bbox, width, height),
                "rows": [[cell.text for cell in row] for row in table.data.grid],
                "cells": [
                    {
                        "text": cell.text,
                        "row_start": cell.start_row_offset_idx,
                        "row_end": cell.end_row_offset_idx,
                        "column_start": cell.start_col_offset_idx,
                        "column_end": cell.end_col_offset_idx,
                        "header": cell.column_header or cell.row_header,
                        "bbox": box(cell.bbox, width, height) if cell.bbox else None,
                    }
                    for cell in table.data.table_cells
                ],
            }
            for table in result.document.tables
            if table.prov
        ]
        payload = {
            "page_no": number,
            "source": "LOCAL_CPU",
            "tables": tables,
            "lines": lines,
            "elapsed_seconds": round(perf_counter() - started, 3),
            "peak_memory_bytes": peak_memory_bytes(),
        }
        pending = work / f"{number}.part"
        pending.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        pending.replace(work / f"{number}.json")
    return 0


def peak_memory_bytes() -> int | None:
    if resource is None:
        return None
    scale = 1 if sys.platform == "darwin" else 1024
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale  # pyright: ignore[reportAttributeAccessIssue]


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1]), Path(sys.argv[2]), [int(arg) for arg in sys.argv[3:]]))
