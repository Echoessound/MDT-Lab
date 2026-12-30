# 从四份原始文件复算三个开发队列

本说明对应 2026 年 12 月 18 日核验的八组确定性 Mock 基线。目标是从公开原表重新得到逐截点结果表和摘要，核对脚本是否复现了当时的输入范围和角色调用数。原始数据按各来源条款获取。复算不需要工作台、数据库、模型连接、旧实验目录或人工答案。

**版本边界**　以下步骤只重建已发布的 `mock-matrix-v2` 基线。新版工作台和普通批处理使用 `mock-matrix-v3`，A2 对当次记录的要求已收紧。需要比较两版时，请按[论文复核附录](G07论文方法与开发结果.md#复核附录)执行。旧归档自带的 `reproduce.py` 直接使用检出版本的默认规则，运行该旧入口时请使用 [9e254b0](https://github.com/Echoessound/MDT-Lab/commit/9e254b03b240a371e969f4352d3f39072816891e) 的源码。原档案和固定指纹保持不变。

## 1. 准备环境

在仓库根目录或独立复算包解压目录执行命令。使用现有项目虚拟环境时可直接进入第 2 步。最小复算环境只需 Python 和 Pydantic 及其依赖。下列版本已在 Python 3.14.4 上离线验证，项目的 Python 3.11.16 和 Pydantic 2.14.2 也得到相同的结果。

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install pydantic==2.13.4 pydantic-core==2.46.4 \
  annotated-types==0.7.0 typing-extensions==4.16.0 typing-inspection==0.4.2
```

首次安装通常需要联网。已备好对应平台的依赖轮子时，可在 `install` 后加 `--no-index --find-links /path/to/wheels`。复算脚本会从当前源码目录导入项目模块。

## 2. 准备原表

把下列原件按给定名称放入 `data/raw/external/`，保留 ZIP 原包、字符编码与换行。若文件已有本地副本，可用 `--cache-dir` 指向其所在目录。发布者下载地址、原始文件 SHA-256、引用和使用条款见[数据登记清单](../data/public_cohorts/datasets.json)中对应记录的 `files`、`citation` 和 `license`。

| 本地文件 | 字节数 | 记录与来源 |
| --- | ---: | --- |
| `acrin_6668_set1.zip` | 276,286 | `acrin-6668-v2`，TCIA 临床包 1，CC BY 3.0 |
| `acrin_6668_set2.zip` | 261,247 | `acrin-6668-v2`，TCIA 临床包 2，CC BY 3.0 |
| `tcia_nsclc_clinical.csv` | 66,643 | `nsclc-radiogenomics-v4`，TCIA 临床表，CC BY 3.0 |
| `tcga_luad_pan2018.tsv` | 158,342 | `tcga-luad-pancan-2018`，TCGA 开放层患者表，遵守 GDC 和 cBioPortal 引用规范 |

独立包不含上表原件。完整仓库已安装项目依赖时，也可运行以下预检命令。缺件时预检会访问登记的下载地址，已有缓存会先核验。该命令不写数据库。

```sh
.venv/bin/python scripts/load_public_cohorts.py --sources acrin1 acrin2 tcia_nsclc_csv tcga_cbioportal_tsv
```

## 3. 运行与判读

```sh
.venv/bin/python -I -B scripts/reproduce_dev_baselines.py --json
```

退出码为 0 且 `passed` 为真表示所有选中队列均与[固定指纹](dev_baseline_sha256.json)一致。默认仅输出汇总，临时映射窗口自动清理。需要核对逐行表时，在本机另指定一个尚不存在的目录。所有选中队列都通过后才一起保存。目录已存在、输入或输出指纹变化均返回非零状态。

```sh
.venv/bin/python -I -B scripts/reproduce_dev_baselines.py --tables-dir outputs/dev_recheck
```

每个队列子目录含 `paired_results.csv` 和 `summary.json`。保留原表和逐行表供组织者复核，避免让初标人员接触方法结果。只核对一个来源时加 `--cohort` 和下表首列的名称。

| 队列 | 病例族 | 开发截点 | 方法记录 | B3 调用 | A3 调用 | 相对 A3 减少 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `acrin_unseen` | 43 | 549 | 4,392 | 1,809 | 4,392 | 58.8% |
| `tcia_nsclc` | 63 | 204 | 1,632 | 884 | 1,632 | 45.8% |
| `tcga_luad` | 148 | 386 | 3,088 | 2,136 | 3,088 | 30.8% |

按 `method_id` 对 `agent_calls` 求和。角色调用包含初审和讨论，减少比例为 `1 - B3 总调用 / A3 总调用`，按百分比保留一位小数。A3 固定全员，B3 按事件选择参与专科。八组读数共享部分轨迹，不能把方法记录当作独立病例数。没有独立参考时，这组数据只能说明模拟流程的调用量，不能判断专科召回、错误放行、真实费用或临床效果。

## 4. 核对历史范围

1. ACRIN 两个源包按登记顺序重建七个窗口。共 251 个登记号，因日期矛盾剔除 16 个。去除最早两个窗口的 12 和 30 个病例，先按 193 个病例族还原父划分，再整族扣除曾用于预检的 50 例。剩余 143 族沿用原划分，仅 43 个开发族参与评分。直接对 143 族重新抽签会改变样本。
2. 三个队列按原协议使用种子 2026、开发比例 0.30。先核对完整队列清单与截点清单，ACRIN 另核对扣除预检后的子清单。划分元数据用于核验分组。只对开发集计算盲审材料摘要和运行八组方法。
3. 每个开发截点对照原病例版本，经 `freeze_context` 截断并核对指纹。每个截点必须恰有 B0、B1、B2、B3、A1、A2、A3、A4 各一行。脚本重建两份结果文件，核对 SHA-256 并从 CSV 重新汇总各组调用，与摘要逐项比较。
4. 对应原发布目录分别为 `acrin_unseen_dev_mock_v1`、`tcia_nsclc_dev_mock_v1`、`tcga_luad_dev_mock_v1`。有原件时可从完整仓库在上一步保存结果后执行下列逐字节比较。独立包本身不需要原发布目录。

```sh
(
  set -eu
  for cohort in acrin_unseen tcia_nsclc tcga_luad; do
    for name in paired_results.csv summary.json; do
      cmp "outputs/dev_recheck/$cohort/$name" "outputs/experiments/${cohort}_dev_mock_v1/$name"
    done
  done
)
```

若复算失败，先查文件名、原表字节和数据版本，再核对清单、映射代码与环境。不要用新运行结果替换固定指纹。正式实验另需独立参考、预先冻结的协议、访问授权与独立复核。
