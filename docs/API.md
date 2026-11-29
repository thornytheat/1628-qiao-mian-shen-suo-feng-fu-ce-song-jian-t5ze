# 服务接口

`GET /api/plan?capacity=12` 返回默认快照下的完整方案。`POST /api/plan` 支持提交本地记录，`packet` 内仅含 `observations` 和 `outcomes` 列表。

`GET /api/summary` 返回简读版。`GET /api/decisions/<case_id>` 回读对应测量与标准化特征。`GET /api/compare?capacity=12&against=0` 显示两档额度的逐单状态变更。

以下模块证据可通过 `/api/modules/` 下的相同名称访问。

- `joint_register`
- `thermal_alignment`
- `joint_sen_fit`
- `bridge_residuals`
- `surface_regimes`
- `lane_booking`

`GET /api/decisions.csv` 导出本次候选。`POST /api/releases` 接受规划请求的原参数及 `expected_generation`、`run_id`。重试同一个运行标识返回原版本，试图用过期版本登记其他方案返回 409。

## 新旧估法回放核验

`GET /api/replay-audit?capacity=12&as_of=144` 在同一份当班可见档案、同一车时总额下分别试排新估法（稳健斜率拟合）和旧估法（分组基线），返回：

- `estimators`：两边各自的排车名单、超出处置线（估计 > 1.7mm）名单、车时耗用和名单摘要 `digest`。
- `difference`：`new_only_above_line`、`old_only_above_line`、`shared_above_line` 与净多查出件数 `net_extra_action_cases`。
- `benefits`：每边已结案、待回执分列的交班收益；`closed + pending_receipt = scheduled`，回执没齐时只报已结案会截断方向，待回执单绝不并入已结案。
- `pending_difference_case_ids`：仅一边排上且尚未结案的单据，必须等回执再定方向。
- `comparisons`：逐单两边估计、状态、业务锁、结案回执与归属（`both`/`new_only`/`old_only`/`neither`）。

`POST /api/replay-audit` 接受与 `/api/plan` 相同的 `capacity`、`as_of`、`packet`，用于替换数据试排。

`POST /api/replay-audit/benefits` 在上述参数外增加 `reference_day`（回执核对日，不得早于当班快照日）。它按当班冻结的两份名单重算收益，不重新排车；`rosters_frozen` 回显原名单以便复现。核对日早于快照日返回 422。

命令行对应 `python -m jointfolio.cli replay`，补回执重算加 `--reference-day`。
