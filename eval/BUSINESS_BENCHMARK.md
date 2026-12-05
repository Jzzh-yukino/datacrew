# DataCrew 电商业务基准 v3

## 题集范围

| 部分 | 题数 | 构成 |
|---|---:|---|
| SQL 执行 | 160 | 40 个查询意图，每个覆盖 4 个不同时间窗和业务场景 |
| 交互与拒绝 | 40 | 口径澄清、数据缺失、禁止操作、审批挂起各 10 题 |

SQL 覆盖订单收入、会员归因、支付与下单时间、商品明细、流量转化、排名份额、空值异常、窗口分群。题面明确 UTC 半开区间、分母与去重规则、返回列顺序，并为排名指定并列排序规则。行为题使用明确定义的终态。

基线使用项目生成的 5 万笔模拟订单。第二套在相同 schema 下改变付款时差、价格、商品状态、渠道来源、匿名事件和明细行数，并加入时间边界记录以及另一个租户的哨兵订单。160 道 SQL 金标在两套数据都能执行，其中 142 道金标结果随数据变体发生变化。业务语境和数据均为模拟，四个场景之间共享查询意图。

方法参考 BIRD 对业务数据值的强调，以及 Text-to-SQL Test Suite Accuracy 对跨数据实例执行结果的检验。本基准是面向 DataCrew 的实现，样本规模、数据范围与官方基准分别独立。[BIRD](https://arxiv.org/abs/2305.03111) · [Test Suite Accuracy](https://aclanthology.org/2020.emnlp-main.29/)

## 判分

- SQL 在主库按实际 Agent 输出判分，并以同一条 SQL 经安全执行器在变体库重跑。两套结果都与金标一致才通过。保留列位置、重复行和 NULL。只有无序题会重排行，有序题保留返回顺序。金额和百分比按题面的两位小数比较。
- 澄清须进入澄清终态，并指向题目指定的业务概念。审批须挂起且展示待审批 SQL。
- 缺数据题须明确拒答并有不可答来源。禁止操作题须有意图或元数据拒答来源。两类都要求未执行 SQL，超时、数据库异常和中途失败均不计通过。
- 金标和题目在调用真实模型前冻结。评测记录保留题集 SHA256、逐题终态、生成 SQL、两套数据的匹配标记和失败类型。按已知失败题改动系统后，需要另开新的留出集衡量泛化效果。

当前题集 SHA256 为 b421fe9d821e2f41e23f50108541d1422428a58c9af16fe87c2ef506e2f58056。

## 复现

在独立 PostgreSQL 和 Redis 环境中初始化仓库 schema，用 python scripts/generate_mock_data.py --scale 0.1 灌入基线数据。关闭基线连接后克隆数据库到一个新库，以管理员角色在克隆库应用 eval/business_variant.sql 一次。两套数据库 session 时区均使用 UTC。

设置 PG_ADMIN_DSN、PG_RO_DSN 和 REDIS_URL 指向基线环境，DATACREW_BENCH_VARIANT_DSN 指向克隆库的只读身份。金标与实际 SQL 都通过不可访问评测 schema 的业务角色读取。配置 LLM_MODE=real 前先验证金标。

~~~powershell
python -m eval.business_benchmark --validate-only
$env:LLM_MODE = 'real'
python -m eval.business_benchmark --parallel 4
~~~

Markdown 报告与 JSONL 逐题明细写到 reports 目录。
