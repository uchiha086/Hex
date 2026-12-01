# Hex Demo (ARAM 海克斯助手复刻原型)

这是一个基于本地 HexBox 架构与数据规范复刻的可运行桌面 Demo，位于 `Desktop\Hex`。

## 文件说明
- `app.py`：置顶半透明悬浮窗界面（基于 `tkinter`），支持一键截屏识别、导入图片识别、模拟三选一测试。
- `data_loader.py`：自动加载本地 `%LOCALAPPDATA%\HexBox\data` 数据包。
- `card_detector.py`：卡片定位器（支持加载 `own-card-detector.onnx` 推理，并内置 16:9 三列固定比例裁剪兜底）。
- `ocr_engine.py`：基于 `mss` 截屏 + `RapidOCR`（ONNX）识别 + `RapidFuzz` 模糊匹配海克斯词库。
- `recommender.py`：结合海克斯梯度（Tier）与阶段胜率偏移（`stage_shift`）计算推荐排序，并展示英雄出装与技能加点。
- `generate_test_shot.py` & `test_e2e.py`：生成 1920x1080 模拟截图并运行端到端测试。

## 启动方式
双击 `run_demo.bat`，或在终端执行：
```bash
python app.py
```
