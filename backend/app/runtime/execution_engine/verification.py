"""
Verification — 验收执行器（真实执行 + 断言比对）

原则：没有执行过的「正确」只是假设。
本模块不做 LLM 打分，只做确定性验证：

    生成代码 → 沙箱真实执行验收用例 → 逐条断言比对 → 结构化报告

验收用例（oracle）在实现之前由需求方 / 独立步骤给定，格式：

    cases = [
        {"name": "add_basic", "code": "assert add(2, 3) == 5"},
        {"name": "stdout", "code": "print(add(1, 1))", "expect_output": "2"},
        {"name": "bad_input", "code": "add('a', 1)", "expect_error": True},
    ]

每条用例 = 基础代码 + 用例代码，在 PythonSandbox 子进程里执行：
- 默认通过条件：进程退出码 == 0
- expect_output：额外要求 stdout.strip() 与期望完全一致
- expect_error=True：期望非零退出（异常路径 / 边界输入）

失败时生成结构化反馈文本（用例名 / 期望 / 实际 / stderr），供上游生成节点
（LLM）针对性修正，而不是盲目重试。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

logger = logging.getLogger("ai_runtime_os.verification")

# 从 Markdown 回复中提取代码块（```python ... ``` 或 ``` ... ```）
_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]+)?[ \t]*\r?\n(.*?)```", re.DOTALL)


@dataclass
class CaseResult:
    """单条验收用例的执行结果。"""

    name: str
    passed: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "reason": self.reason,
        }


@dataclass
class VerificationReport:
    """一次验收的完整报告。"""

    passed: bool
    total: int = 0
    passed_count: int = 0
    failed_count: int = 0
    cases: list[CaseResult] = field(default_factory=list)
    error: str = ""          # 准备阶段失败（无代码 / 无用例 / 语言不支持）
    code_excerpt: str = ""   # 被验收代码的片段（便于排查）

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total": self.total,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "cases": [c.to_dict() for c in self.cases],
            "error": self.error,
        }

    def failed_cases(self) -> list[CaseResult]:
        return [c for c in self.cases if not c.passed]

    def feedback_text(self, max_chars: int = 2000) -> str:
        """给上游生成节点的结构化失败报告（供 LLM 针对性修正）。"""
        if self.error and not self.cases:
            return f"[验收未执行] {self.error}"
        lines = [
            f"[验收失败] {self.failed_count}/{self.total} 条用例未通过，"
            f"通过 {self.passed_count} 条。请针对以下失败用例修改代码：",
        ]
        for c in self.failed_cases():
            lines.append(f"\n--- 用例: {c.name} ---")
            if c.reason:
                lines.append(f"原因: {c.reason}")
            if c.stderr:
                lines.append(f"stderr:\n{c.stderr.strip()[-800:]}")
            if c.stdout:
                lines.append(f"stdout:\n{c.stdout.strip()[-400:]}")
        text = "\n".join(lines)
        return text[:max_chars]


def extract_python_code(text: str) -> str:
    """从 LLM 回复中提取 Python 代码。

    - 有 ``` 围栏：取最后一个代码块（生成节点常先解释再给完整代码）
    - 没有围栏：整段文本即代码
    """
    raw = str(text or "")
    blocks = _FENCE_RE.findall(raw)
    if blocks:
        return blocks[-1].strip("\n")
    return raw.strip()


def _normalize_cases(raw: Any) -> list[dict[str, Any]]:
    """把多种形态的用例配置规整为 list[dict]。

    支持：
    - list[dict] / list[str]
    - JSON 字符串（模板参数替换后是字符串形态）
    - 单个代码片段字符串
    """
    if not raw:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text[0] in "[{":
            import ast
            import json
            try:
                raw = json.loads(text)
            except (ValueError, TypeError):
                try:
                    # 模板参数替换 str(list) 得到 Python repr（单引号），用 literal_eval 兜底
                    raw = ast.literal_eval(text)
                except (ValueError, SyntaxError, TypeError):
                    raw = [{"name": "case_1", "code": text}]
        else:
            raw = [{"name": "case_1", "code": text}]
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    cases: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            cases.append({"name": f"case_{idx + 1}", "code": item})
        elif isinstance(item, dict):
            code = item.get("code") or item.get("snippet") or ""
            if not str(code).strip():
                continue
            cases.append({
                "name": str(item.get("name") or f"case_{idx + 1}"),
                "code": str(code),
                "expect_output": item.get("expect_output", item.get("expect_stdout")),
                "expect_error": bool(item.get("expect_error", False)),
                "timeout_sec": item.get("timeout_sec"),
            })
    return cases


async def verify_python(
    code: str,
    cases: Iterable[Any],
    *,
    timeout_sec: int = 10,
    sandbox_factory: Any = None,
    smoke: bool = False,
    task_id: str = "",
) -> VerificationReport:
    """在 Python 沙箱中真实执行验收用例并断言比对。

    Args:
        code: 被测 Python 代码
        cases: 验收用例（dict / str / JSON 字符串）
        timeout_sec: 单条用例超时（秒）
        sandbox_factory: 可注入的沙箱构造器（测试用）；默认走共享 SandboxManager
        smoke: cases 为空时退化为一条冒烟用例（仅执行模块级代码，验证语法与导入期不报错）
        task_id: 所属任务（默认沙箱管理器的复用键用 verify:<task_id>，运维页可见活跃沙箱）
    """
    base_code = str(code or "").strip()
    norm_cases = _normalize_cases(cases)

    if not base_code:
        return VerificationReport(passed=False, error="未找到待验收的代码（生成节点没有输出代码块）")
    if not norm_cases and smoke:
        norm_cases = [{"name": "smoke", "code": "pass"}]
    if not norm_cases:
        return VerificationReport(passed=False, error="未配置验收用例（cases 为空）")

    managed = sandbox_factory is None
    if managed:
        from app.runtime.ops_state import get_shared_sandbox_manager
        from app.runtime.sandbox.models import SandboxType, SecurityPolicy, SecurityLevel

        sandbox_manager = get_shared_sandbox_manager()
        scoped_task_id = f"verify:{task_id or 'adhoc'}"

        async def _acquire(case_timeout: int):
            policy = SecurityPolicy(
                level=SecurityLevel.MEDIUM,
                max_execution_time_sec=int(case_timeout),
            )
            # 同一任务的多次验收复用同一个沙箱；运维页可看到真实活跃沙箱统计
            return await sandbox_manager.get_or_create(
                task_id=scoped_task_id,
                sandbox_type=SandboxType.PYTHON,
                security=policy,
            )

        factory = None
    else:
        factory = sandbox_factory

    results: list[CaseResult] = []
    for case in norm_cases:
        case_timeout = int(case.get("timeout_sec") or timeout_sec or 10)
        script = (
            base_code
            + f"\n\n# ── acceptance case: {case['name']} ──\n"
            + str(case["code"])
            + "\n"
        )
        try:
            sandbox = await _acquire(case_timeout) if managed else factory(case_timeout)
            res = await sandbox.execute(script, auto_invoke_main=False)
        except Exception as e:  # 沙箱自身故障：记为失败而不是崩掉任务
            results.append(CaseResult(
                name=case["name"], passed=False, exit_code=-1,
                reason=f"沙箱执行异常: {type(e).__name__}: {e}",
            ))
            continue

        exit_code = int(getattr(res, "exit_code", 0) or 0)
        stdout = str(getattr(res, "output", "") or "")
        stderr = str(getattr(res, "error", "") or "")
        duration_ms = float(getattr(res, "duration_ms", 0.0) or 0.0)

        passed = True
        reason = ""
        infra_error = (
            stderr.startswith("Security check failed")
            or stderr.startswith("Resource check failed")
            or "timed out" in stderr.lower()
        )
        if infra_error:
            passed = False
            reason = stderr
        elif case.get("expect_error"):
            if exit_code == 0:
                passed = False
                reason = "期望用例抛出错误，但实际正常退出（exit_code=0）"
        else:
            if exit_code != 0:
                passed = False
                reason = f"断言/执行失败（exit_code={exit_code}）"
            else:
                expect = case.get("expect_output")
                if expect is not None and stdout.strip() != str(expect).strip():
                    passed = False
                    reason = f"输出不符：期望 {str(expect)!r}，实际 {stdout.strip()!r}"

        results.append(CaseResult(
            name=case["name"], passed=passed, exit_code=exit_code,
            stdout=stdout[-2000:], stderr=stderr[-2000:],
            duration_ms=duration_ms, reason=reason,
        ))

    passed_count = sum(1 for r in results if r.passed)
    failed_count = len(results) - passed_count
    report = VerificationReport(
        passed=failed_count == 0,
        total=len(results),
        passed_count=passed_count,
        failed_count=failed_count,
        cases=results,
        code_excerpt=base_code[:500],
    )
    logger.info(
        "Verification: passed=%s (%d/%d)", report.passed, passed_count, len(results),
    )
    return report
