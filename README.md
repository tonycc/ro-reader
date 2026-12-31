# RO 单据工作台

RO 单据工作台读取本地 Excel base 文件，按当前 Customer Profile 校验并装配 PI、PO、Invoice 和 Packing List；RO Profile 还支持 SK/YM 使用的 CI/RO_PL。应用采用“本地启动器 + 浏览器”形态，业务数据不离开用户电脑。

本工具是单据装配器，不负责生成 `INV#`、`SK/YM INVOICE NO.`、PI 编号或业务日期。缺少这些输入时，工具会返回阻断错误或待选择项，不会自动编造。

## 当前能力

- PO 视角：查看和编辑 `PO record` 行，预览及导出 PI/PO。
- Invoice 视角：按发票标识聚合当前 Profile 出货数量大于 0 的行，跨 PO 检查、预览和导出发票/装箱单。
- Excel 模板渲染：保留模板字体、边框、合并单元格、行高、列宽和打印设置。
- PDF 导出：先生成 `.xlsx`，再使用本机 LibreOffice 无头转换。Invoice/PL 的 PDF 会叠主体印章；缺章文件不阻断导出。
- 字段溯源：预览字段可查看源 Sheet、行、字段或计算规则。
- 分级校验：区分阻断错误、警告和待选择输入。
- 多客户工作区：内置 `ro`、`pf`、`shefish` Profile，可保存多个 base 文件配置并从顶部快速切换。
- PF 订单检查：按 SAP 聚合客户订单数量，提醒低于 MOQ 或不是整箱数量。
- PF PI/PO 预览：不合规 Quantity 标红，感叹号展示后端警告原文；Invoice/PL 出货数量不标红。
- 列对应关系：表头对不上时显示黄色提示，可在工作台把逻辑字段指到实际 Excel 列。
- CLI、FastAPI 和工作台 UI 共享同一核心业务包。

RO Profile 支持的主体与内部单据类型：

| 卖方 | 买方 | PI | PO | INVOICE / PL | CI / RO_PL |
| --- | --- | :---: | :---: | :---: | :---: |
| SK | YM | ✅ | — | ✅ | ✅ |
| YM | GS PTE | ✅ | — | ✅ | ✅ |
| GS PTE | EMAX PTE | ✅ | ✅ | ✅ | — |
| EMAX PTE | PF | ✅ | ✅ | ✅ | — |

`CI` / `RO_PL` 是 SK/YM 的 RO 版商业发票和装箱单。SK/YM 没有 PO 模板。

PF Profile 使用同一贸易链，但能力矩阵为：GS PTE、EMAX PTE 支持 PI/PO/INVOICE/PL，SK、YM 仅支持 PI。PF 的 Invoice 与 PL 来自两个独立模板，预览分别进入独立页面，组合导出时分别生成后打入同一 ZIP。

SHEFISH Profile 支持 GS PTE、EMAX PTE 的 PI/PO/INVOICE/PL，以及 SK 的 PI/INVOICE/PL。GS PTE 的 PO 按工厂同时生成 SK、YM 两份：组合产品分别取轮子价、杆子价，单杆仅进入 YM，单轮仅进入 SK；多份文件自动打成 ZIP，文件名增加 `_SK` / `_YM` 后缀。Invoice 与 PL 使用独立模板。当前未提供 YM 出具的单据模板。

## 环境要求

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Node.js 20+ 和 [pnpm](https://pnpm.io/) 9+
- macOS、Windows 或 Linux
- PDF 导出需要预装 [LibreOffice](https://www.libreoffice.org/)

如果 `soffice` 不在标准安装位置，可设置 `RO_SOFFICE_PATH`。没有 LibreOffice 时，PDF 导出返回 `PDF_CONVERTER_UNAVAILABLE`，Excel 导出不受影响。

macOS 正式版若 PDF 导出超时，请先手动打开 LibreOffice，完成首次启动或权限确认后重试；若仍失败，检查 LibreOffice 能否正常打开导出的 Excel。工作台不会自动修改系统权限或切换转换器。

## 开发模式启动

```bash
python3 scripts/release_version.py sync
uv sync --all-packages
cd frontend && pnpm install && cd ..

# 真实 base 文件不入库；开发时生成合成 fixture
uv run python tests/fixtures/generate_synthetic_base.py

# 终端 1：后端
uv run uvicorn ro_workbench_api.app:app --reload --host 127.0.0.1 --port 54321

# 终端 2：前端
cd frontend && pnpm run dev
```

开发页面默认位于 `http://localhost:6173`。

## 输入工作簿

base 文件必须是 `.xlsx`，并符合所选 Profile 的三张逻辑 Sheet。当前实际名称为：

| Profile | 产品主数据 | PO/出货记录 | 客户订单 |
| --- | --- | --- | --- |
| `ro` | `DATA BASE`（表头 4，数据 5） | `PO record`（表头 4，数据 5） | `客户PO`（表头 1，数据 2） |
| `pf` | `DATA BASE TEMPLATE`（表头 2，数据 3） | `PO RECORD 26`（表头 1，数据 2） | `new PO template`（表头 1，数据 2） |
| `shefish` | `DATA BASE`（表头 1，数据 2） | `PO RECORD 2026`（表头 1，数据 2） | `New PO`（表头 1，数据 2） |

Sheet、表头位置和字段别名分别位于 `customer_profiles/<profile_id>/base_schema.yaml`。表头匹配前会压缩换行和多余空格；PF/SHEFISH 的数字月份表头在读取边界转换为字符串。

主要关联关系：

```text
客户PO.Purchasing Document = PO record.PO NO.
客户PO.Material            = PO record.SAP Number
PO record.SAP Number       = DATA BASE.SAP
```

## 工作台流程

### 1. 配置文件

在顶部“管理工作区”中新建配置，填写显示名称、Customer Profile 和 base `.xlsx` 绝对路径。先“检测路径”，再保存并“设为当前”；保存配置不会自动切换。配置由后端保存在用户配置目录，顶部工作区切换器可快速切换，任一时刻只有一个当前工作区。

PF 示例应选择 `/path/to/Template PF/PO RECORD 2026.xlsx`，不是只填写模板文件夹。

SHEFISH 工作区选择 Profile `SHEFISH`，绑定 `template SHEFISH/SHEFISH DATA BASE & PR.xlsx`。三张表通过 `PO#`、`Item Number` 关联，不要求 SAP 或订单行号。出货数量严格按 `INV#` 中的 YYMM 读取同名月份列；仅有发票号、没有当月出货量时不会产生票据组。

### 2. 选择业务视角

左侧队列支持 PO 和 Invoice 两类对象：

- PO：用于订单数据检查和 PI/PO 工作流。
- Invoice：由实际出货行聚合的票据组，用于 Invoice/PL 或 CI/RO_PL 工作流。

### 3. 数据检查

- PO 数据表支持双击编辑，保存后直接写回 base 文件，并使内存快照失效。
- Invoice 检查表只读，展示票据组成员行、PO、SAP、出货数量和问题。

当前没有撤销/重做或导出历史；编辑前请保留业务文件备份。

### 4. 单据预览

预览由后端返回结构化 JSON，前端按 header、明细、合计和备注区域渲染。单据标题、出具方抬头和字段标签从当前 mapping 引用的 Excel 模板读取，区域位置由 `preview_content.layout` 声明；明细列名来自模板真实表头。点击预览字段可查看其来源。预览不会先生成临时 Excel。PF 的 PI/PO 若未满足 MOQ 或整箱，Quantity 会标红；这两类提醒不再出现在预览顶部黄条，数据检查页仍保留。

### 5. 导出

导出确认页可选择一个或多个主体、单据类型及 Excel/PDF 格式。多个结果会打成 ZIP。工作台产物先写入 session 临时目录，再通过浏览器下载；session 一小时无活动后会被清理。

## 核心业务规则

- PI/PO 数量取当前 Profile 的客户 PO `Order Quantity`。
- RO 的 INVOICE/PL/CI/RO_PL 数量取 `PO record.SHIP QTY`。
- PF 的 INVOICE/PL 数量根据 `INV#` 中的 YYMM 读取 `PO RECORD 26` 的 `2601`–`2612` 月度列。
- `Category = 1/2` 的工厂主体为 YM，`Category = 3` 的工厂主体为 SK。
- RO 的 SK/YM 发票号取 `SK/YM INVOICE NO.`；GS PTE 取 `INV#`；EMAX PTE 给 `INV#` 添加 `-P`。PF 的 GS/EMAX 均保持 `INV#` 原值。
- 价格按主体和 Category 从 `DATA BASE` 的价格矩阵读取。
- `amount = quantity × unit_price`，金额使用 `Decimal`。
- `CTNS = quantity / 外箱`。
- `TOTAL CBM = L × W × H / 1,000,000 × CTNS`。
- RO PL 重量沿用既有单箱重量 × 箱数口径；PF PL 按月度出货数量重算箱数，并换算重量和 CBM。
- PF 对每个 PO 内相同 SAP 的客户订单数量先聚合，再检查 `MOQ` 和 `round value`；不合规返回 high warning，不阻断流程。
- 当前仅支持 USD。

## 校验结果

| 类型 | 含义 |
| --- | --- |
| `blocking_error` | 数据或模板不足，禁止导出 |
| `warning` | 可以继续，但需要复核；带 `high` 或 `low` 严重度 |
| `missing_inputs` | 数据存在多个合法候选，需要用户选择主体或发票号 |

典型阻断包括缺少 Sheet/表头、SAP 不存在、订单数量缺失、发票号不匹配和模板 mapping 不存在。公式缓存值为空时，核心包会按规则回退计算并产生警告。

PF 订单提醒使用稳定 code `MOQ_NOT_MET` 和 `FULL_CARTON_NOT_MET`，详情包含 SAP、订单数量、门槛/整箱值、余数及 `new PO template` 的定位信息。数据检查页展示这两类 high warning；PI/PO 预览把同一提醒标在 Quantity 上。

## CLI

CLI 当前支持 `PI`、`PO`、`INVOICE`、`PL`、`CI`、`RO_PL`，输出格式仅开放 `xlsx` 和 `zip`。`--profile` 默认使用 `ro`，需要指定其它客户时显式传入 Profile ID；CLI 始终显式接收 `--base`，不会读取 GUI 工作区或 `current_workspace_id`。PDF 目前由工作台/API 暴露。

```bash
# PI
uv run ro-generate \
  --base tests/fixtures/synthetic_base.xlsx \
  --po 4500099999 \
  --docs pi \
  --seller "GS PTE" \
  --output-dir /tmp/ro-output

# 指定发票号导出 Invoice + PL
uv run ro-generate \
  --base tests/fixtures/synthetic_base.xlsx \
  --po 4500099999 \
  --docs invoice,pl \
  --seller "GS PTE" \
  --invoice-no INV-2603-001 \
  --output-format zip \
  --output-dir /tmp/ro-output \
  --json
```

完整参数以实际帮助为准：

```bash
uv run ro-generate --help
```

PF CLI 示例：

```bash
uv run ro-generate \
  --profile pf \
  --base "/path/to/Template PF/PO RECORD 2026.xlsx" \
  --po 4500752093 \
  --docs pi,po \
  --seller "GS PTE" \
  --output-dir /tmp/pf-output
```

稳定退出码：

| 状态 | 退出码 |
| --- | ---: |
| 成功 | 0 |
| 阻断错误 | 1 |
| 参数错误 | 2 |
| 需要补充选择 | 3 |

`--json` 模式下 stdout 只输出 JSON，日志和提示写入 stderr。

## API

工作台后端当前提供 29 个 `/api` 端点：

| 分组 | 端点 |
| --- | --- |
| 健康与文件 | `GET /api/health`、`POST /api/check-path` |
| Profile/工作区 | `GET /api/profiles`、`GET /api/workspaces`、`POST /api/workspaces`、`PATCH /api/workspaces/{id}`、`DELETE /api/workspaces/{id}`、两种 validate、activate、`GET /api/bootstrap` |
| Session | `POST /api/session/open`、`POST /api/session/refresh` |
| Invoice | 列表、inspection、preview、export、export-batch |
| PO | 数据、issues、preview、edit、export、export-batch |
| Schema | issues、mappings、override |
| 下载 | `GET /api/download` |

Profile/工作区配置端点不依赖业务 session；Invoice、PO、预览、编辑、导出和下载请求通过 `X-Session-Id` 关联 Profile、base 文件与临时输出目录。

## 架构

```text
ro_generator
  ├── ro-generate CLI
  └── ro_workbench_api
        └── Vue 3 frontend
              └── PyInstaller launcher
```

- `packages/ro_generator`：领域模型、读取、校验、解析、预览、渲染、PDF 和打包。
- `packages/ro_workbench_api`：HTTP、session、序列化和静态资源服务。
- `frontend`：Vue 3 + TypeScript + Pinia 工作台。
- `packages/ro_workbench_launcher`：随机端口、单实例、浏览器和托盘生命周期。
- `customer_profiles/ro`：12 个 `.xlsx`、18 份 mapping 和 RO schema/rules。
- `customer_profiles/pf`：10 个 `.xlsx`、10 份 mapping 和 PF schema/rules。

业务判断只能写在 `ro_generator`。API、CLI、前端和启动器必须保持薄壳。

## 测试与质量检查

```bash
uv run pytest packages/ro_generator packages/ro_workbench_api -q
uv run ruff check .
uv run ruff format --check .
uv run mypy packages

cd frontend
pnpm run type-check
pnpm run build
pnpm run test:e2e
pnpm run test:e2e:http
```

Python 回归覆盖核心装配、API 和启动器；Playwright 覆盖单据预览、导出及隔离真实 HTTP 工作区流程。测试数量以当前收集结果为准。CI 分别覆盖 Python、前端/E2E，以及 macOS/Windows 启动器构建。发布版本见根目录 `VERSION`，当前为 `1.6.3`。

## 1.6.3 更新

- 兼容 **PF** `DATA BASE` 行 1 斜杠合并价格组标签（如 `中间商价格6/7`、`厂家价格3/4`），`options` 填写单版本号（如 `中间商价格7`、`中间商价格4`）时可自动命中且字面独立组优先。
- 更新 **PF `EMAX PTE`** Invoice 与 PL 模板及规则：Invoice 表头 `F6/G6` 替换为 `ETA TO KCDC-Warehouse:`、PL 表头 `I7/J7` 新增 `ETA TO KCDC-Warehouse：`（均取 `PO RECORD 26` 的 `ETA TO KCDC-Warehouse` 列）；Invoice 明细新增第 `I` 列 `PI ETA DATE`（取 `ETA TO KCDC-Warehouse( EX-FACTORYDATE+55days)PI ETA` 列，兼容日期与分批纯文本）。
- 启用 **PF `EMAX PTE`** Invoice 的 Combo 成本拆分（跟随所选 DDP 价格组的 `ROD` / `REEL` 列）。
- 修复 **PF `EMAX PTE`** Invoice 明细及成本拆分区 `PO item Line Number` 漏配问题（改为从 `PO RECORD 26.ITEM LINE#` 取值）；**PF `GS PTE` / `EMAX PTE`** Invoice 表头 `Number of Cartons`（`B16`）自动汇总本单出货总箱数（与同单 PL `TOTAL CTNS` 一致）。

## 1.6.2 更新

- 调整 **FOLSOM** 模具与佣金品名取值规则：`EMAX PTE` 模具发票（收款用 / 内部）品名取 `PO RECORD` H 列 `EP开给ALL LINK发票 模具品名`，`STAR EVERLAST` B 套（做账用）Invoice 与 PL 品名取 I 列 `星耀恒开给ALL LINK佣金品名（B套做账用）`，对应列为空时严格留空不回退 G 列。
- 更新 **FOLSOM** 运行时 Excel 模板样式与字体，并将 `ALL LINK` Invoice `F7` 标签修正为 `Document Date:`。
- 工作台底部状态栏新增当前系统版本号展示（`v1.6.2`）。

## 1.6.1 更新

- 调整 **FOLSOM** 月度出货数量取数规则：扫描 `PO RECORD` 所有 6 位月份列（`202601`～`202612`），当仅有一列非空且大于 0 时直接取该列，支持发票号沿用 PI 日期而跨月出货；多列非空时按 `INVOICE#` 中的 `YYYYMM` 精确匹配，未命中时不猜测。
- 新增自动化 Release 流水线（`.github/workflows/release.yml`），推送 `v*` tag 后自动完成 macOS / Windows 双端构建与 GitHub Release 发布。

## 1.6.0 更新

- 新增 **FOLSOM** Customer Profile（`folsom`）：支持 `ALL LINK`、`EMAX PTE`、`STAR EVERLAST`、`GS OD` 4 个主体、9 段 LDP 价格体系、18 份清理后的运行时模板与 25 份 YAML mapping。
- 扩展核心包与 API 支持 Invoice / PL 多变体预览与组合导出（共享模板自动合并双 Sheet、多文件自动打包 ZIP）、FOLSOM 独立每行 `1~CTNS` 装箱箱号、6 位年月 `YYYYMM` 出货列解析及 `ALL LINK` 按 PO# 前缀（`M` / `F` / `TF`）动态切换 NJ / FL 仓库地址。
- 移除未声明装箱列的公式回退误报与 Invoice 视角缺失客户 PO 的噪音告警；在预览页禁用 `GS OD` 的 PO 按钮并在切换主体时自动回切 `PI`。
- 调整工作台内容区页签顺序为 **单据预览 | 导出确认 | 数据检查**，默认选中「单据预览」。

## 1.5.2 更新

- 在 `AGENTS.md` 记录 Cloud Agent 的启动端口与工具链：API `127.0.0.1:54321`、Vite `127.0.0.1:6173`、uv Python 3.11、pnpm 9.15.9 和 `soffice`。

## 1.5.1 更新

- SHEFISH 的 EMAX、GS、SK PI 按 2026-10 模板分列 `PI Number` 与 `PO Number`：PI# 取 `PO RECORD 2026.PI#`，缺失时阻断；PO# 取 `New PO.PO#`。
- GS PI 的 Bill To / Ship To 地址拆为三行。

## 1.5.0 更新

- 新增 SHEFISH 客户工作区及 12 份单据模板，GS 采购订单可分别导出 SK/YM 工厂单据。
- PF PI 按客户订单行去重完整订单数量，保留不同订单行；缺价时单价、金额和总额留空并告警，真实零单价正常显示。
- 修复 PF GS PI/Invoice 长地址、中文缺值提示及 Invoice 成本拆分说明的 PDF 显示，完善 macOS LibreOffice 转换环境与超时恢复提示。
- PF/SHEFISH 的 9 份 GS 模板明确指定公司标题字体，避免连续 PDF 导出时装饰字体替换不稳定；保留字号、粗体及其他版式。

## 桌面构建与用户测试

桌面应用使用 `packages/ro_workbench_launcher/ro-workbench.spec` 通过 PyInstaller 构建。构建机必须与目标平台一致：macOS 包在 macOS 构建，Windows 包在 Windows 构建。前置依赖为 Python 3.11+、uv、Node.js 20+ 和 pnpm 9+。

### 本地构建

先在仓库根目录同步依赖并构建前端：

```bash
python3 scripts/release_version.py sync
uv sync --all-packages

cd frontend
pnpm install --frozen-lockfile
pnpm run build
cd ..

# 发布前核对所有包、API、前端和安装包版本
uv run python scripts/verify_release_metadata.py

uv run pyinstaller \
  packages/ro_workbench_launcher/ro-workbench.spec \
  --distpath dist \
  --workpath build \
  --noconfirm
```

构建产物为：

- macOS：`dist/赛肯单据生成工具.app`。可用 `open "dist/赛肯单据生成工具.app"` 启动测试；分发时建议压缩为 ZIP 或制作 DMG。
- Windows：`dist/赛肯单据生成工具/赛肯单据生成工具.exe`。将整个文件夹一起压缩，不能只分发 `.exe`。

macOS 可使用以下命令压缩 App：

```bash
VERSION="$(python3 scripts/release_version.py)"
ditto -c -k --sequesterRsrc --keepParent \
  "dist/赛肯单据生成工具.app" \
  "dist/赛肯单据工具-${VERSION}-mac.zip"
```

Windows PowerShell 可使用以下命令压缩目录：

```powershell
$version = (python scripts/release_version.py).Trim()
Compress-Archive `
  -Path "dist\赛肯单据生成工具" `
  -DestinationPath "dist\赛肯单据工具-$version-windows.zip" `
  -Force
```

### CI 构建

`.github/workflows/build-launcher.yml` 支持 macOS 和 Windows 矩阵构建。可在 GitHub Actions 中手动运行 `build-launcher` workflow，下载以下用户测试包：

```text
赛肯单据工具-<VERSION>-mac.dmg
赛肯单据工具-<VERSION>-windows.zip
```

CI 生成的包内会额外放入面向用户的 `README.txt`。它由 workflow 在构建时生成，不是根目录 `README.md` 的自动副本；修改用户安装说明时需要同步检查 `.github/workflows/build-launcher.yml`。

正式发行使用 GitHub Releases。发布前等待同一提交的 Python、前端/E2E 和 macOS/Windows 打包检查通过，再从该次构建下载 DMG 与 Windows ZIP，核对包内版本和内容，将两份安装包及 `SHA256SUMS.txt` 上传至对应 `v<VERSION>` 标签的 Release。Actions artifact 仅保留 3 天，不作为长期下载地址。

### 用户测试注意事项

- 首次打开 macOS App 可能需要右键应用并选择“打开”。
- Windows 未签名包可能触发 SmartScreen，测试时选择“更多信息 → 仍要运行”。
- PDF 导出需要用户预装 LibreOffice；Excel 导出不依赖 LibreOffice。Invoice/PL 的 PDF 会盖主体印章，缺章文件时仍可导出。
- 启动器会自动打开浏览器；如果没有打开，可访问终端提示的 `http://127.0.0.1:<端口>`。
- 用户通过工作台选择本地 `.xlsx` base 文件，业务文件不会被打进安装包。
- 退出应用请使用系统托盘菜单中的“退出”。

当前用户测试以 spec 命令和 CI workflow 为准。

发布版本唯一手写源为根目录 `VERSION`。修改版本后执行 `python3 scripts/release_version.py sync`，再执行 `uv lock` 更新锁文件；CI 会在构建前自动同步派生元数据并读取 `VERSION` 生成安装包文件名和用户说明。

## 文档

文档入口见 [`docs/README.md`](docs/README.md)。产品现状、UI、工程实现和字段规则分别维护，已完成的一次性实施计划不留在主分支中。
