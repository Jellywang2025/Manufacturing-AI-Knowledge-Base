# OCR Golden Eval（首批多版式扫描合同）

- `cases.json` 固定 2 种版式与 14 个期望字段。单栏合同和四象限合同各含 3 个关键字段和 4 个描述字段，包含红章压字。金额、合同编号、签订日期均须定位到原文，单次离线扫描的关键值等待人工核准。
- `native-capture.json` 来自真实 `Docling 2.74.0 + RapidOCR 3.6.0 + ONNX Runtime 1.23.2` 离线识别。模型来自项目冻结清单，字体为 Debian 文泉驿微米黑。未手工填充或修正预测。原图可用 `replay.py` 按冻结版式再生。标题和正文显式使用 Pillow 的 BASIC 排版，复现首批原图像素。带 Pango 的 Debian 镜像会启用 RAQM 默认排版，字符间距和红章附近的 OCR 读数可能随之变化。
- 描述最低置信度 0.85，红章、涂抹或夹带关键值时不自动放行。非关键实际放行率采用「正确自动放行 ÷ 全部 8 个描述字段」，保留红章字段、缺失及低置信度作为分母。阈值为 70%。关键误放、描述误放、通用取材泄漏和实际原文框逐项输出。
- 首次真实放行结果为关键定位 6/6、关键误放 0、描述正确自动放行 7/8（87.5%）、描述误放 0。四象限样本实际将盖章金额 `39000元` 识别为 `B9000元`，原框有效定位，识别值仍有误，保留待核。

从 `backend` 运行，产物路径指向仓库外的任务目录。离线模型及解释器通过 `OCR_MODELS_DIR` 和 `OCR_PYTHON` 由运行环境提供。

```text
python -m evals.ocr.replay --capture <任务目录>/capture.json
python -m evals.ocr.replay --replay evals/ocr/native-capture.json
pytest -m slow tests/test_ocr_golden_04b.py
```

已有 CI 慢检从冻结真实 OCR 输出重跑本次生产放行规则。有冻结模型的环境可设 `MAKB_OCR_GOLDEN_LIVE=1`，让同一测试文件从 HTTP 正式上传开始重跑真实识别和公开页进度。
