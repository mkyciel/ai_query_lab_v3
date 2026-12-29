# ai_query_lab_v3 项目协作约定

## 定位与技术栈
- 本仓库是借贷 AI 问数 **v3 独立演进仓库**（原 `ai_query_lab_v2` 冻结只读，严禁修改或跨仓 import）。
- 技术栈：Python 3.9+、SQLite、sqlglot、本地零框架 Web 服务（`src/app.py` + `src/web/`）。
- 核心目录：`src/`（统一语义目录、工具箱、查询清单、双引擎、核对闸门、Web）、`data/business/lending_v2.db`（20 表仿真库）、`data/platform/catalog/`（统一语义目录真相源）、`eval/`（公开开发集与报告）、`tests/fast/` 与 `tests/slow/`。

## 不可逾越红线
1. **盲测零泄漏**：严禁读取、列举或引用仓库外盲测文件；盲测题原文与标准 SQL 严禁落盘进报告、Excel 或 `logs/llm_calls/`。
2. **全仓零业务硬编码**：严禁在 `src/` 源码或 Prompt 模板中写入任何业务表名、专属字段名、指标 ID、枚举码值或业务口语词；全部业务语义外置在 `data/platform/catalog/`。
3. **不靠模型自证核对**：交付前核对以 `sqlglot` AST 与统一语义目录程序查表为主判，不得轻信模型自称“已包含/已核对”。
4. **中文与无终端化**：面向人阅读的日志、报错、状态说明与界面一律使用自然简体中文；本机无 `node`，前端 JS 语法检查用 `/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc` 或 Python。
5. **真实企业级大数仓约束**：所有方案必须按真实大规模多表、大宽表（200+ 表、单表 80～200 列）场景设计；严禁全库灌入或无上限展开整张候选表元数据（禁止退化回 v2 L0 兜底模式），入口上下文必须严格受固定检索预算约束，表内字段明细由工具循环按需拉取。

## 常用验证命令
- 快测（每次提交必跑）：`PYTHONPATH=src python3 -m unittest discover -s tests/fast -p 'test_*.py' -v`
- 全仓零硬编码守卫：`PYTHONPATH=src python3 -m unittest tests/fast/test_zero_business_hardcoding.py -v`
- 慢测（实库与 95 指标核验）：`PYTHONPATH=src python3 -m unittest discover -s tests/slow -p 'test_*.py' -v`
- 一键启动：`./start_lab.sh`
