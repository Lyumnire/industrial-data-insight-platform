# AI-assisted
"""validate_sql 的生成式安全性质；固定最小反例仍沉淀在 test_sqlguard.py。"""
from __future__ import annotations

import pytest
import sqlglot
from hypothesis import given, settings, strategies as st
from sqlglot import exp

from app.sqlguard import SQLValidationError, validate_sql


# 独立安全 oracle：刻意不从被测实现导入 FORBIDDEN，防止白名单同步被削弱。
_EXPECTED_FORBIDDEN_NAMES = (
    "Insert", "Update", "Delete", "Drop", "Alter", "Create", "Truncate",
    "Grant", "Revoke", "Command", "Into", "Merge", "TruncateTable",
)
_EXPECTED_FORBIDDEN = tuple(
    getattr(exp, name) for name in _EXPECTED_FORBIDDEN_NAMES if hasattr(exp, name)
)


_TABLES = st.sampled_from(("process_output", "quality_inspections", "t"))
_COLUMNS = st.sampled_from(("id", "produced_qty", "qualified_qty", "*"))
_WHITESPACE = st.text(alphabet=" \t\r\n", max_size=6)
_SAFE_PADDING = st.sampled_from(("", " /* harmless */ ", "\n-- harmless\n"))
_SPECIAL_TEXT = st.text(
    alphabet=st.sampled_from(("a", "b", "0", "1", " ", ";", "'", "\\", "`", '"', "/", "*", "-", "#", "工", "序")),
    max_size=16,
)
_COMMENT_TEXT = st.text(
    alphabet=st.sampled_from(("a", "b", "0", "1", " ", "'", "\\", "`", '"', "-", "#", "工", "序")),
    max_size=16,
)


@st.composite
def _base_select(draw: st.DrawFn) -> str:
    """生成不带根级 LIMIT 的简单 SELECT。"""
    return f"SELECT {draw(_COLUMNS)} FROM {draw(_TABLES)}"


@st.composite
def _query_without_limit(draw: st.DrawFn) -> str:
    """覆盖简单查询、UNION、CTE 和子查询，根级 LIMIT 由用例单独添加。"""
    shape = draw(st.integers(min_value=0, max_value=3))
    if shape == 0:
        return draw(_base_select())
    if shape == 1:
        return f"{draw(_base_select())} UNION {draw(_base_select())}"
    if shape == 2:
        return f"WITH cte AS ({draw(_base_select())}) SELECT * FROM cte"
    return f"SELECT * FROM ({draw(_base_select())}) AS nested"


def _parse_one(output: str) -> exp.Expression:
    """独立 oracle：输出必须恰好是一条 sqlglot 可解析语句。"""
    statements = [statement for statement in sqlglot.parse(output, read="mysql") if statement is not None]
    assert len(statements) == 1
    return statements[0]


def _root_limit(root: exp.Expression) -> int:
    limit = root.args.get("limit")
    assert limit is not None
    return int(limit.expression.name)


@settings(max_examples=80, deadline=None)
@given(
    base=_query_without_limit(),
    original_limit=st.one_of(st.none(), st.integers(min_value=0, max_value=2000)),
    max_limit=st.integers(min_value=1, max_value=1000),
)
def test_accepted_output_is_single_readonly_sql_with_bounded_limit(
    base: str, original_limit: int | None, max_limit: int
) -> None:
    sql = base if original_limit is None else f"{base} LIMIT {original_limit}"
    output = validate_sql(sql, max_limit=max_limit)
    root = _parse_one(output)

    assert isinstance(root, (exp.Select, exp.Union))
    assert all(not isinstance(node, _EXPECTED_FORBIDDEN) for node in root.walk())
    expected_limit = max_limit if original_limit is None else min(original_limit, max_limit)
    assert _root_limit(root) == expected_limit


@settings(max_examples=80, deadline=None)
@given(base=_query_without_limit(), max_limit=st.integers(min_value=1, max_value=1000))
def test_validation_is_idempotent(base: str, max_limit: int) -> None:
    output = validate_sql(base, max_limit=max_limit)
    assert validate_sql(output, max_limit=max_limit) == output


_FORBIDDEN_SQL = (
    ("INSERT INTO t VALUES (1)", "禁止语句"),
    ("UPDATE t SET produced_qty = 0", "禁止语句"),
    ("DELETE FROM process_output", "禁止语句"),
    ("DROP TABLE process_output", "禁止语句"),
    ("ALTER TABLE t ADD COLUMN c INT", "禁止语句"),
    ("CREATE TABLE t (id INT)", "禁止语句"),
    ("TRUNCATE TABLE t", "禁止语句"),
    ("GRANT ALL ON *.* TO u", "禁止语句"),
    ("REVOKE ALL ON *.* FROM u", "禁止语句"),
    ("SELECT * FROM t INTO OUTFILE '/x'", "语法错误"),
)


@settings(max_examples=80, deadline=None)
@given(case=st.sampled_from(_FORBIDDEN_SQL), prefix=_WHITESPACE, suffix=_SAFE_PADDING)
def test_forbidden_statements_are_rejected_under_padding(
    case: tuple[str, str], prefix: str, suffix: str
) -> None:
    statement, category = case
    with pytest.raises(SQLValidationError) as exc_info:
        validate_sql(f"{prefix}{statement}{suffix}")
    assert category in str(exc_info.value)


@settings(max_examples=80, deadline=None)
@given(left=_query_without_limit(), right=_query_without_limit())
def test_multiple_readonly_statements_are_rejected(left: str, right: str) -> None:
    with pytest.raises(SQLValidationError) as exc_info:
        validate_sql(f"{left}; {right}")
    assert "多语句" in str(exc_info.value)


@settings(max_examples=80, deadline=None)
@given(body=_COMMENT_TEXT, style=st.sampled_from(("block", "line", "hash")))
def test_semicolon_inside_comment_is_rejected(body: str, style: str) -> None:
    if style == "block":
        sql = f"SELECT 1 /* {body}; */"
    elif style == "line":
        sql = f"SELECT 1 -- {body};"
    else:
        sql = f"SELECT 1 # {body};"
    with pytest.raises(SQLValidationError) as exc_info:
        validate_sql(sql)
    assert "注释内含分号" in str(exc_info.value)


@settings(max_examples=80, deadline=None)
@given(body=_SPECIAL_TEXT, delimiter=st.sampled_from(("'", '"')))
def test_semicolon_inside_mysql_string_is_allowed(body: str, delimiter: str) -> None:
    # MySQL 合法字符串：反斜杠双写、当前定界符成对转义；正文必含一个额外分号。
    encoded = f"{body};{body}".replace("\\", "\\\\").replace(delimiter, delimiter * 2)
    output = validate_sql(f"SELECT {delimiter}{encoded}{delimiter} AS text_value")
    assert isinstance(_parse_one(output), exp.Select)


@settings(max_examples=80, deadline=None)
@given(name=_SPECIAL_TEXT)
def test_semicolon_inside_quoted_identifier_is_allowed(name: str) -> None:
    encoded = f"{name};{name}".replace("`", "``")
    output = validate_sql(f"SELECT `{encoded}` FROM t")
    assert isinstance(_parse_one(output), exp.Select)


@settings(max_examples=80, deadline=None)
@given(name=_SPECIAL_TEXT, body=_COMMENT_TEXT, style=st.sampled_from(("block", "line", "hash")))
def test_comment_semicolon_after_quoted_identifier_is_rejected(name: str, body: str, style: str) -> None:
    encoded = (name or "id").replace("`", "``")
    if style == "block":
        comment = f"/* {body}; */"
    elif style == "line":
        comment = f"-- {body};"
    else:
        comment = f"# {body};"
    with pytest.raises(SQLValidationError) as exc_info:
        validate_sql(f"SELECT `{encoded}` FROM t {comment}")
    assert "注释内含分号" in str(exc_info.value)
