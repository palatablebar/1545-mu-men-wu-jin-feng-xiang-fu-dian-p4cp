# 木门五金封箱复点验证目录

AI/ML · 传统ML · 中型

修改业务链路时先检查受影响模块的测试，再运行整套 `pytest`。回归记录须能够定位到具体单据或计算值。

## 功能模块

| 编号 | 功能 | 核对内容 | 核心文件 | 独立测试 |
|---|---|---|---|---|
| M1 | 装箱单据 | 单据版次与隔离 | `src/hingepack/packing_plans/service.py` | `tests/test_packing_plans.py` |
| M2 | 扫码截止 | 截止日和成熟标签 | `src/hingepack/scan_cutoffs/service.py` | `tests/test_scan_cutoffs.py` |
| M3 | 五金特征 | 原始数据到特征 | `src/hingepack/kit_vectors/service.py` | `tests/test_kit_vectors.py` |
| M4 | 箱型聚类 | 训练及可重复推断 | `src/hingepack/hardware_medoids/service.py` | `tests/test_hardware_medoids.py` |
| M5 | 箱型实绩 | 回放误差及可信区间 | `src/hingepack/kit_evaluation/service.py` | `tests/test_kit_evaluation.py` |
| M6 | 货型差异 | 差异定位和外推审查 | `src/hingepack/retail_mix/service.py` | `tests/test_retail_mix.py` |
| M7 | 封箱复点 | 硬规则与额度分配 | `src/hingepack/bench_recount/service.py` | `tests/test_bench_recount.py` |
| M8 | 封签记录 | 单据及额度证据 | `src/hingepack/seal_certificate/service.py` | `tests/test_seal_certificate.py` |
| M9 | 回放逐班 | 开班派单复现与对账 | `src/hingepack/shift_replay/service.py` | `tests/test_shift_replay.py` |

## 深度登记

| 编号 | 边界 | 判断 | 处理位置 | 测试定位 |
|---|---|---|---|---|
| TRAP-14 | 同版不同读数 | 两条都隔离，换序结论一致 | `src/hingepack/packing_plans/service.py` | `tests/test_packing_plans.py::test_conflicting_same_version_is_order_independent` |
| TRAP-19 | 多个规则或外推标记重叠 | 硬约束优先，保留全部命中码 | `src/hingepack/bench_recount/service.py` | `tests/test_bench_recount.py::test_hard_rule_precedes_outside_reference` |
| TRAP-23 | 标签落在窗口的终点 | 终点进入隔离段，窗口为半开区间 | `src/hingepack/scan_cutoffs/service.py` | `tests/test_scan_cutoffs.py::test_half_open_days` |
| TRAP-32 | 大偏移细方差与常数列 | 中心化后累加，常数列尺度为一 | `src/hingepack/kit_vectors/service.py` | `tests/test_kit_vectors.py::test_cancellation_safe_scaling` |
| TRAP-42 | 拟合窗口后才回传结果 | 依标签成熟时间屏蔽，未来数据不参与拟合 | `src/hingepack/scan_cutoffs/service.py` | `tests/test_scan_cutoffs.py::test_mature_label_cannot_cross_partition` |
| TRAP-43 | 回放没有成熟记录 | 记录未定义状态，避免以零误差替代 | `src/hingepack/kit_evaluation/service.py` | `tests/test_kit_evaluation.py::test_no_outcome_gets_undefined_metrics` |
| TRAP-44 | 校准样本不足 | 分派前转人工判读并保留原因 | `src/hingepack/kit_evaluation/service.py` | `tests/test_kit_evaluation.py::test_empty_calibration_requires_review` |
| TRAP-53 | 单条推断与混批 | 复用冻结参数，各条估计完全一致 | `src/hingepack/hardware_medoids/service.py` | `tests/test_hardware_medoids.py::test_input_batch_invariance` |
| TRAP-54 | 特征版本与模型不配对 | 拒绝继续推断并要求重拟合 | `src/hingepack/hardware_medoids/service.py` | `tests/test_hardware_medoids.py::test_mismatched_model_input_version_fails` |
| TRAP-61 | 回放按开班时点复现 | 只用开班前已到站的单据与实绩，未来结果不参与本班拟合 | `src/hingepack/shift_replay/service.py` | `tests/test_shift_replay.py::test_each_shift_only_sees_history_on_file_at_open` |
| TRAP-62 | 校准缺正常或异常实绩 | 暂停规则照常，其余转人工并保留原因 | `src/hingepack/shift_replay/service.py` | `tests/test_shift_replay.py::test_pause_rule_survives_missing_calibration_but_rest_go_manual` |
| TRAP-63 | 补录晚到实绩后重跑 | 派单与工位占用逐班不变，只有对账更新 | `src/hingepack/shift_replay/service.py` | `tests/test_shift_replay.py::test_late_backfill_is_reconciled_without_moving_the_dispatch` |
| TRAP-64 | 待核箱与结转占用 | 待核箱照计工位与额度，占用加总守恒 | `src/hingepack/shift_replay/service.py` | `tests/test_shift_replay.py::test_pending_boxes_still_hold_bench_capacity` |
| TRAP-65 | 补录落在更高版次 | 只有对上派单版次的实绩才计入 | `src/hingepack/shift_replay/service.py` | `tests/test_shift_replay.py::test_backfill_into_a_newer_revision_is_not_counted` |
