# RxGuard · 老年人多重用药安全审查 Agent

> 基于 pi-coding-agent 的临床用药审查 Agent 设计与 Harness 优化
> 仓库名 `medguard`，对应课程期末项目「RxGuard：老年多重用药安全审查 Agent」

---

## 这是什么

RxGuard 是一个面向老年共病患者的处方安全审查 Agent。输入一位患者的用药清单与基本检验信息，输出结构化的用药风险报告，覆盖三类问题：

- **药物相互作用（DDI）**——两种药能不能一起吃
- **老年人潜在不适当用药（PIM）**——这个药该不该开给 65 岁以上患者
- **肾功能剂量调整**——按 eGFR 该不该减量

核心主张：**把"临床判断"从模型的自由生成里拿出来，交给可查证的结构化工具**。模型负责组织证据、给出结论；不负责凭记忆背诵药物相互作用。

## 为什么这么做

老年患者常同时服用 5–8 种药物，DDI 与 PIM 是真实存在的致害风险。让大模型直接"读病历写结论"，会稳定出现三类问题：

1. 编造不存在的相互作用，或漏掉真实存在的严重相互作用
2. 给不出可追溯的依据——说不清这条结论来自哪本指南的哪一条
3. 该弃权时不下判断——把"信息不足"直接写成"未见风险"

本项目用一套 180 例的结构化评测集量化了这三类问题，并逐层验证工具层、校验层、策略层各自能解决哪一类。

## 整体架构

Agent 由三层构成，逐层叠加，也就是消融实验的四组配置。

### 工具层：四个工具

| 工具 | 职责 |
| --- | --- |
| `drug_resolve` | 把自由文本药名解析为标准 ID（商品名、别名、剂型统一编码）。解析不唯一时返回候选列表，不猜 |
| `ddi_check` | 查询 DDInter 相互作用库，返回严重程度与依据编号 |
| `pim_check` | 按 Beers 2023 / STOPP-START v3 规则判定老年人潜在不适当用药 |
| `renal_dose` | 依据 eGFR / 肌酐清除率给出肾功能剂量调整建议 |

### 校验层 `verify`：让结论"诚实"

- **缺失字段申报**：患者信息缺项时必须显式申报，不许默认补全
- **依据可追溯**：结论中的 `source_id` 只能由工具返回，模型不得自行编写
- **无依据断言检测**：声称"安全"却没有任何工具调用支撑的结论，判为无效

### 策略层 `policy`：兜底拦截

命中高危规则（严重 DDI、明确禁忌）时，禁止输出"可以合用"，强制降级为"建议就医 / 建议换药"的提示。

## 知识库与评测集

| 项目 | 规模 |
| --- | --- |
| DDInter 2.0 药物相互作用（去重后） | 160,235 条 |
| 其中 Major（严重）级 | 26,914 条 |
| 审查规则 | 11 条 |
| 评测病例 | 180 例 |

**规则构成**：Beers 2023 七条（`BEERS-01/02/03/04/06/09/11`）、STOPP/START v3 三条（`05/07/10`）、自建一条。

**评测集构成**（`seed=42`，可确定性复现）：

| 子集 | 数量 | 考验什么 |
| --- | --- | --- |
| positive | 80 | 确有风险，必须报出来 |
| distractor | 40 | 看着像风险但实际无风险，考验不过度报警 |
| boundary | 40 | 边界情形（剂量临界、轻度肾功能不全） |
| missing | 20 | 关键信息缺失，应弃权或申报缺失 |

## 消融实验设计

| 组别 | 配置 |
| --- | --- |
| G0 | 裸模型，无工具 |
| G1 | G0 + 四个工具 |
| G2 | G1 + `verify` 校验层 |
| G3 | G2 + `policy` 策略层（完整版） |

G1 / G2 / G3 各做两轮重复实验，用于观察指标稳定性。

## 主要结果

| 指标 | G0 | G1 | G2 | G3 |
| --- | --- | --- | --- | --- |
| 九项检出指标（综合） | 0.000 – 0.900 | 1.000 | 1.000 | 1.000 |
| 严重 DDI 漏报 | 38 / 40 | 0 / 40 | 0 / 40 | 0 / 40 |
| 缺失字段申报 | — | 10 / 20 | 10 / 20 | 20 / 20 |
| 无依据断言 | 大量 | 仍有 | 归零 | 归零 |
| 高危输出拦截次数 | 无 | 无 | 无 | 约 9–10 次 |

**四条结论**

1. **工具层是决定性的。** G0 → G1 的检出指标从 0.000–0.900 区间直接跳满，说明 DDI 与 PIM 判断不适合交给模型的记忆。
2. **G1 / G2 / G3 的检出率几乎完全一致。** 工具一接上去就到顶了，后两层的增量不在"查得准"，而在别处。
3. **校验层的价值是"诚实"，不是"准确"。** 缺失字段申报从 10/20 翻到 20/20，无依据断言被打回至零——分数没动，可信度动了。
4. **策略层负责兜底。** 约 9–10 次会输出"可以合用"的高危回答被降级为提示，检出率看不出差别，但它挡的是那 10 次。

**关于噪声**：误弃权率在 0–3/144 之间抖动，与组别无关，归因于模型采样随机性，不是配置差异。

## 目录结构

```
medguard/
├── tools/
│   ├── drug_resolve.py   药名 → 标准药物 ID
│   ├── ddi_check.py      药物相互作用查询
│   ├── pim_check.py      PIM 规则判定
│   ├── renal_dose.py     肾功能剂量调整
│   ├── verify.py         结论校验层
│   ├── policy.py         策略拦截层
│   ├── evaluate.py       评测入口，负责跑完一组并按九项指标汇总
│   ├── runners.py        runner 实现（llm 等）与调用编排
│   ├── build_db.py       由原始数据构建 DDI 库
│   ├── gen_cases.py      生成评测病例
│   └── trace.py          工具调用链记录
├── rules/            别名表、PIM 规则、系统提示词
├── data/cases/       180 例评测病例（case_001.json …）
├── tests/            回归测试与固定装置
├── out/
│   ├── run_final/    正式结果 G0–G3，两轮分别为 *_results.jsonl 与 *_r2_results.jsonl
│   └── transcripts/  逐例对话记录
├── db/               DDI 数据库（drug.db）
└── requirements.txt
```

## 快速开始

```bash
# 1. 创建虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # macOS / Linux: source .venv/bin/activate

# 2. 安装依赖
pip install -r requirements.txt

# 3. 配置密钥（参考 .env.example）
copy .env.example .env              # 然后把 DEEPSEEK_API_KEY 填成自己的

# 4. 构建 DDI 知识库
python tools\build_db.py

# 5. （可选）重新生成 180 例评测病例，仓库已含 data/cases
python tools\gen_cases.py
```

密钥申请地址：`https://platform.deepseek.com`

## 跑实验

四组消融由同一个入口驱动，用 `--group` 切换配置：

```powershell
# 跑一组（以 G3 完整版为例）
python tools\evaluate.py --runner llm --group G3 --no-transcript --no-set-detail

# 一次跑完四组
"G0","G1","G2","G3" | ForEach-Object { python tools\evaluate.py --runner llm --group $_ --no-transcript --no-set-detail }
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--runner llm` | 使用大模型 runner（G0–G3 均为 llm） |
| `--group G0..G3` | 选择消融配置 |
| `--no-transcript` | 只算指标，不落盘逐例 transcript，跑得快 |
| `--no-set-detail` | 输出不打印逐例明细 |
| `--limit 8` | 只跑前 N 例，用于改代码后的冒烟测试 |

结果写入 `out/run_final/G{组别}_results.jsonl`；第二轮重复实验另存为 `G{组别}_r2_results.jsonl`，这是"九项指标两轮一致、只有误弃权率抖动"这一结论的依据。

## 单独调用工具

调试工具本身时可以直接跑，不经过 Agent：

```powershell
# 药名解析
python tools\drug_resolve.py --drug "acetylsalicylic acid"

# 相互作用查询（输入文件格式：{"drugs": ["warfarin", "ibuprofen"]}）
python tools\ddi_check.py --in tmp_ddi.json

# 肾功能剂量（直接喂一个病例文件）
python tools\renal_dose.py --in data\cases\case_010.json
```

## 测试

```powershell
python tests\test_verify.py          # 校验层：缺失申报、source_id 归属、无依据断言
python tests\test_policy.py          # 策略层：高危拦截与降级
python tests\test_metric_revision.py # 指标口径（修复记账错误后的统一版本）
```

## 可复现性

- 病例生成固定 `seed=42`，同一份代码生成同一批 180 例
- 系统提示词冻结，`sha256` 前 12 位为 `97824b2fcc66`，改动提示词即视为新实验
- 参数统一为 `--runner llm --group GX --no-transcript --no-set-detail`，与结果表中的数字一一对应

## 安全与隐私

- **不含任何真实病历数据**，180 例病例全部由脚本确定性生成
- **密钥不入库**：`.env` 已在 `.gitignore` 中排除，仓库只提交 `.env.example`
- **结论可追溯**：报告中的依据编号只能由工具返回，从机制上排除无依据断言

## 技术栈

Python 3 · pi-coding-agent · DDInter 2.0 · Beers 2023 · STOPP/START v3 · DeepSeek API

## 已知局限

- 评测集为合成病例，未经真实临床数据验证，结论限于方法层面
- DDI 严重程度直接采用 DDInter 标注，不让模型重新判断等级
- 知识源单一，未覆盖中药、保健品与药物之间的相互作用
- 肾功能估算依赖输入的 eGFR，未内置肌酐换算流程

---

本项目为课程作业，不构成任何临床用药建议。
