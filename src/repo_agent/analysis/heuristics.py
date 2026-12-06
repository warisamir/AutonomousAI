"""Language-independent scanner: a small, explicit rule table, no external tools.

It reads source files as text and reports risky constructs that look the same in
most languages (disabled TLS verification, string-built SQL, wildcard CORS,
swallowed exceptions, hard-coded credential assignments). Every rule is a
regular expression over one line, so it is fast, deterministic and free, and it
reports only what it can point at with a ``file:line``.

Messages are fixed text per rule. They never quote the matched line, so a
hard-coded credential is reported by location and never copied anywhere.
Findings are leads for the root-cause stage, not verdicts.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from repo_agent.analysis.findings import Finding, Severity
from repo_agent.indexing.inventory import language_for
from repo_agent.indexing.walk import walk_repository

MAX_FILE_BYTES = 512 * 1024
MAX_LINE_CHARS = 400  # longer lines are minified or generated
MAX_FINDINGS_PER_RULE = 50
SOURCE_LANGUAGES = frozenset(
    {
        "python", "javascript", "typescript", "go", "rust", "java", "kotlin",
        "csharp", "ruby", "php", "c", "cpp", "swift",
    }
)  # fmt: skip
_PLACEHOLDER = re.compile(
    r"(changeme|change-me|example|placeholder|your[-_]|xxx|<.+>|\$\{|%\(|process\.env|"
    r"getenv|environ|dummy|sample|test|redacted|\*{3,})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Rule:
    rule_id: str
    pattern: re.Pattern[str]
    severity: Severity
    message: str
    languages: frozenset[str] | None = None  # None = every source language


def _r(
    rule_id: str,
    pattern: str,
    severity: Severity,
    message: str,
    languages: Iterable[str] | None = None,
) -> Rule:
    return Rule(
        rule_id,
        re.compile(pattern, re.IGNORECASE),
        severity,
        message,
        frozenset(languages) if languages else None,
    )


RULES: tuple[Rule, ...] = (
    _r(
        "tls-verification-disabled",
        r"rejectUnauthorized\s*:\s*false|InsecureSkipVerify\s*:\s*true|verify\s*=\s*False|"
        r"NoopHostnameVerifier|TrustAllCerts|ALLOW_ALL_HOSTNAME_VERIFIER|"
        r"CURLOPT_SSL_VERIFYPEER\s*,\s*(false|0)",
        "high",
        "TLS certificate verification is disabled",
    ),
    _r(
        "sql-string-concatenation",
        r"(execute\w*|query\w*|prepareStatement|createQuery|createNativeQuery|raw)\s*\(\s*"
        r"(f?[\"'`][^\"'`]*[\"'`]\s*\+|f[\"'][^\"']*\{)",
        "high",
        "SQL appears to be built by concatenating or interpolating values",
    ),
    _r(
        "dynamic-code-execution",
        r"(?<![\w.])eval\s*\(|new\s+Function\s*\(|Runtime\.getRuntime\(\)\.exec|"
        r"\bos\.system\s*\(|child_process\.exec\s*\(",
        "high",
        "Dynamic code or shell execution is used",
    ),
    _r(
        "hardcoded-credential",
        r"(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)\w*\s*[:=]\s*"
        r"[\"'][^\"'\s]{8,}[\"']",
        "medium",
        "A credential-like value appears to be assigned as a literal",
    ),
    _r(
        "cors-allows-any-origin",
        r"allowedOrigins?\s*\(\s*[\"']\*[\"']|origin\s*:\s*[\"']\*[\"']|"
        r"Access-Control-Allow-Origin[\"']?\s*[,:]\s*[\"']\*|AllowAnyOrigin",
        "medium",
        "CORS allows any origin",
    ),
    _r(
        "csrf-protection-disabled",
        r"csrf\s*\(\s*\)\s*\.\s*disable|csrf\s*:\s*false|csrf\.disable|@csrf_exempt",
        "medium",
        "CSRF protection is disabled",
    ),
    _r(
        "swallowed-exception",
        r"catch\s*(\([^)]*\))?\s*\{\s*\}|except[^:\n]*:\s*pass\b|rescue\s*(=>\s*\w+)?\s*;?\s*end\b",
        "medium",
        "An exception is caught and silently ignored",
    ),
    _r(
        "unsafe-html-injection",
        r"dangerouslySetInnerHTML|\.innerHTML\s*=|v-html\s*=",
        "medium",
        "Raw HTML is injected into the page",
    ),
    _r(
        "blocking-sleep",
        r"Thread\.sleep\s*\(|time\.sleep\s*\(|\.block\s*\(\s*\)",
        "low",
        "A blocking call can stall a request thread",
    ),
    _r(
        "stack-trace-printed",
        r"\.printStackTrace\s*\(|traceback\.print_exc\s*\(",
        "low",
        "A stack trace is printed instead of being logged or handled",
    ),
)


def scan_heuristics(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    per_rule: dict[str, int] = {}
    for walked in walk_repository(root):
        language = language_for(walked.rel_path)
        if language not in SOURCE_LANGUAGES or walked.size_bytes > MAX_FILE_BYTES:
            continue
        try:
            text = Path(walked.abs_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if len(line) > MAX_LINE_CHARS or _is_comment(line):
                continue
            for rule in RULES:
                if rule.languages is not None and language not in rule.languages:
                    continue
                if per_rule.get(rule.rule_id, 0) >= MAX_FINDINGS_PER_RULE:
                    continue
                if not rule.pattern.search(line):
                    continue
                if rule.rule_id == "hardcoded-credential" and _PLACEHOLDER.search(line):
                    continue
                per_rule[rule.rule_id] = per_rule.get(rule.rule_id, 0) + 1
                findings.append(
                    Finding(
                        tool="heuristic",
                        rule_id=rule.rule_id,
                        severity=rule.severity,
                        path=walked.rel_path,
                        line=number,
                        message=rule.message,
                    )
                )
    return findings


def _is_comment(line: str) -> bool:
    stripped = line.lstrip()
    return stripped.startswith(("//", "#", "*", "/*", "--", "<!--"))
