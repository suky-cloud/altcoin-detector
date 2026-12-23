# altcoin-detector

山寨币短线位置检测器：扫描币安 USDT 永续合约，按走线质量与趋势/博弈形态给机会位置打分，输出推荐入场区、止损、止盈、推荐杠杆与 10U 本金情景收益，可推送到飞书群。

**只检测 + 提醒，不下单。** 这是半量化监控：系统负责盯盘和筛选，人看盘决定打不打。历史回测中机械趋势线策略并不赚钱，检测结果是观察候选，不是必胜信号，更不是投资建议。

## 检测什么

数据源为币安 UM 永续公开 API（无需 key）。币池：24h 成交额靠前的流动性币 + 异动币，上限 80 个，排除 BTC/ETH。主周期 15 分钟，1 小时看趋势，只用已收盘 K 线。

九类位置，多空都观察：

| 类型 | 含义 |
| --- | --- |
| `breakout_long` | 两根 15m 放量突破被反复测试的压力位 |
| `breakdown_short` | 两根 15m 放量跌破被反复测试的支撑位 |
| `support_bounce_long` | 上升趋势线支撑回踩拒绝 |
| `resistance_reject_short` | 下降趋势线阻力拒绝 |
| `range_support_long` | 震荡博弈：阴阳交替、支撑位反复测试后拒绝/吞没确认 |
| `range_resistance_short` | 震荡博弈：阻力位拒绝/吞没确认 |
| `false_break_long` | 假跌破支撑后收回（长下影） |
| `false_break_short` | 假突破阻力后收回（长上影） |
| `pump_exhaustion_short` | 爆拉力竭做空观察（高风险标注） |

## 评分与推荐

0–100 分，走线质量与趋势占大头：测试/触线次数、量比、1 小时趋势对齐（博弈类不强制）、位置新鲜度、K 线质量、流动性，过热追高扣分。健康线门槛：线只被测 2 次时必须有强放量确认才可能过线。

建议阈值：`>=75` 强信号，`70–74` 观察级。

每条信号包含：币名、方向、分数及构成、推荐入场区、止损、止盈 1/2、盈亏比、失效条件、图表链接，以及：

- **推荐杠杆**（最高 10x）：按止损距离定，止损越远杠杆越低，让一单止损约亏 1U（10U 本金的 10%）
- **10U 本金情景收益**：推荐杠杆与 10x 两种口径下到止盈/止损的 U 数，已扣约手续费、不含资金费
- **保本胜率**：分数不是胜率，不编造期望值；保本胜率告诉你这类单子胜率要高过多少才不亏

## 使用

只依赖 Python 3 标准库。

```bash
# 扫描一轮，输出 JSON
python3 detector.py --min-score 70 --pretty

# 只扫指定币
python3 detector.py --symbols SOLUSDT,XRPUSDT --pretty

# 单测（合成数据，不访问网络）
python3 -m unittest -v
```

注意：部分地区直连币安 API 会被限制（如返回 451），请在可正常访问币安公开 API 的机器上运行。

## 飞书提醒

`hook_filter.py` 做去重（同币同类 6 小时内不重复，分数明显提升除外），`feishu_send.py` 把新信号推到飞书群自定义机器人：

```bash
export FEISHU_WEBHOOK_URL='https://open.feishu.cn/open-apis/bot/v2/hook/xxxx'
python3 detector.py --min-score 70 | python3 hook_filter.py seen.json | python3 feishu_send.py
```

webhook 也可放在 env 文件里，用 `ALT_DETECTOR_ENV_FILE` 指定路径（默认 `./.env`），文件里写 `FEISHU_WEBHOOK_URL=...`。切勿把真实 webhook 提交到仓库。

定时运行示例（每 15 分钟一轮，crontab）：

```cron
*/15 * * * * cd /path/to/altcoin-detector && python3 detector.py --min-score 70 | python3 hook_filter.py seen.json | python3 feishu_send.py
```

## 已知限制

- 摆动点确认有两根 K 线延迟；水平位与趋势线是简化模型，识别不了所有市场结构
- 入场/止损/止盈未考虑滑点、盘口深度、资金费与成交概率
- 评分是筛选排序工具，不是胜率或收益保证

## License

MIT
