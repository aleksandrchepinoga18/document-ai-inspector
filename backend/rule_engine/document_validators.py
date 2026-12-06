"""Code-owned multi-document checks, independent of document roles and industries."""

from decimal import Context, Decimal, DecimalException, Inexact, localcontext
from operator import add, ge, gt, le, lt, mul, sub, truediv
from typing import Annotated, Literal

from pydantic import Field, model_validator

from backend.comparison.rules import evaluate
from backend.rule_engine.contracts import Contract, Decision, Key
from backend.rule_engine.document_set import ObservedScalar, ObservedTable, PresentDocument
from backend.rule_engine.validators import SCALAR_COMPARISON, Validator, ValidatorRegistry


class Compare(Contract):
    operation: Literal["equal", "before", "after", "at_most", "at_least"] = "equal"


class Arithmetic(Contract):
    operation: Literal["add", "subtract", "multiply", "divide"]


class TableCompare(Contract):
    key: Key
    columns: Annotated[tuple[Key, ...], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def unique_fields(self):
        if self.key in self.columns or len(set(self.columns)) != len(self.columns):
            raise ValueError("Use distinct comparison columns apart from the row key.")
        return self


class TableTotal(Contract):
    key: Key
    amount: Key
    quantity: Key | None = None
    unit_price: Key | None = None

    @model_validator(mode="after")
    def operands(self):
        if (self.quantity is None) != (self.unit_price is None):
            raise ValueError("Line multiplication requires both operands.")
        columns = [field for field in (self.key, self.amount, self.quantity, self.unit_price) if field is not None]
        if len(set(columns)) != len(columns):
            raise ValueError("Use distinct total columns.")
        return self


def _unknown(reason: str) -> Decision:
    return Decision(status="unknown", reason=reason)


def _verified(ok: bool, success: str, failure: str) -> Decision:
    return Decision(status="match" if ok else "mismatch", reason=success if ok else failure)


def _present(_parameters, _facts) -> Decision:
    return Decision(status="match", reason="verified_input_present")


_COMPARISONS = {"before": lt, "after": gt, "at_most": le, "at_least": ge}


def _ordered(fact: ObservedScalar):
    interval = fact.normalized.interval
    if fact.data_type == "decimal" and interval is not None and interval.low == interval.high and interval.low is not None:
        return interval.low, interval.unit
    if fact.data_type == "date" and fact.normalized.identifier is not None:
        return fact.normalized.identifier, None
    return None


def _compare(params: Compare, facts) -> Decision:
    left, right = facts
    if left.data_type != right.data_type:
        return _unknown("incompatible_fact_type")
    if params.operation == "equal":
        status, reason = evaluate(left.normalized, right.normalized)
        return Decision(status=status, reason=reason)
    a, b = _ordered(left), _ordered(right)
    if a is None or b is None or a[1] != b[1]:
        return _unknown("incompatible_ordered_values")
    return _verified(_COMPARISONS[params.operation](a[0], b[0]), "ordered_as_required", "order_violation")


def _link(_parameters, facts) -> Decision:
    source, target = facts
    if (source.pin.document_id == target.pin.document_id or source.data_type not in {"identifier", "text"}
            or source.data_type != target.data_type):
        return _unknown("unverified_link_endpoints")
    return _verified(source.normalized.identifier == target.normalized.identifier, "link_confirmed", "link_conflict")


def _range(_parameters, facts) -> Decision:
    if len({fact.data_type for fact in facts}) != 1:
        return _unknown("incompatible_fact_type")
    items = tuple(_ordered(fact) for fact in facts)
    if None in items or len({item[1] for item in items}) != 1:
        return _unknown("incompatible_range_values")
    actual, low, high = (item[0] for item in items)
    if low > high:
        return _unknown("inverted_range")
    return _verified(low <= actual <= high, "inside_range", "outside_range")


def _decimal(fact):
    if fact is None or fact.data_type != "decimal":
        return None
    return _ordered(fact)


def _tolerance(_parameters, facts) -> Decision:
    items = tuple(_decimal(item) for item in facts)
    if None in items or len({item[1] for item in items}) != 1:
        return _unknown("incompatible_tolerance_values")
    if items[0][1] == "%":
        return _unknown("ambiguous_percent_tolerance")
    actual, nominal, margin = (item[0] for item in items)
    if margin < 0:
        return _unknown("negative_tolerance")
    with localcontext(Context(prec=60)):
        return _verified(abs(actual - nominal) <= margin, "within_tolerance", "outside_tolerance")


_ARITHMETIC = {"add": add, "subtract": sub, "multiply": mul, "divide": truediv}


def _calculate(operation, left, right):
    a, unit_a = left
    b, unit_b = right
    if operation in {"add", "subtract"}:
        if unit_a != unit_b:
            return None
        unit = unit_a
    elif operation == "multiply":
        if unit_a is not None and unit_b is not None:
            return None
        unit = unit_a if unit_a is not None else unit_b
    else:
        if b == 0 or (unit_b is not None and unit_a != unit_b):
            return None
        unit = unit_a if unit_b is None else None
    with localcontext(Context(prec=60)) as context:
        context.traps[Inexact] = True
        try:
            return _ARITHMETIC[operation](a, b), unit
        except DecimalException:
            return None


def _arithmetic(params: Arithmetic, facts) -> Decision:
    left, right, reported = (_decimal(fact) for fact in facts)
    if left is None or right is None or reported is None:
        return _unknown("missing_numeric_operand")
    computed = _calculate(params.operation, left, right)
    if computed is None or computed[1] != reported[1]:
        return _unknown("unsupported_arithmetic")
    return _verified(computed[0] == reported[0], "arithmetic_consistent", "arithmetic_conflict")


def _indexed(table: ObservedTable, key: str):
    rows = {}
    for row in table.rows:
        item = row.cells.get(key)
        if item is None or item.data_type not in {"identifier", "text"} or item.normalized.identifier is None:
            return {}, "missing_row_id"
        identity = item.normalized.identifier
        if identity in rows:
            return {}, "duplicate_row_id"
        rows[identity] = row
    return rows, None


def _table_compare(params: TableCompare, facts) -> Decision:
    left, right = facts
    a, issue_a = _indexed(left, params.key)
    b, issue_b = _indexed(right, params.key)
    if issue_a or issue_b:
        return _unknown(issue_a or issue_b)
    if not a or a.keys() != b.keys():
        return _unknown("missing_corresponding_rows")
    statuses = set()
    for key in a:
        for column in params.columns:
            first, second = a[key].cells.get(column), b[key].cells.get(column)
            if first is None or second is None:
                return _unknown("missing_row_value")
            statuses.add(_compare(Compare(), (first, second)).status)
    if "unknown" in statuses:
        return _unknown("incompatible_row_values")
    return _verified("mismatch" not in statuses, "table_rows_agree", "table_row_conflict")


def _table_total(params: TableTotal, facts) -> Decision:
    table, total = facts
    rows, issue = _indexed(table, params.key)
    if issue:
        return _unknown(issue)
    reported = _decimal(total)
    if not rows or reported is None:
        return _unknown("missing_total_or_rows")
    summands, lines_agree = [], True
    for row in rows.values():
        amount = _decimal(row.cells.get(params.amount))
        if amount is None or reported[1] != amount[1]:
            return _unknown("missing_or_incompatible_line_amount")
        if params.quantity is not None:
            left = _decimal(row.cells.get(params.quantity))
            right = _decimal(row.cells.get(params.unit_price))
            calculated = _calculate("multiply", left, right) if left is not None and right is not None else None
            if calculated is None or calculated[1] != amount[1]:
                return _unknown("missing_or_incompatible_line_operands")
            lines_agree &= calculated[0] == amount[0]
        summands.append(amount[0])
    with localcontext(Context(prec=60)):
        return _verified(lines_agree and sum(summands, Decimal(0)) == reported[0],
                         "line_total_consistent", "line_total_conflict")


_SCALAR = ObservedScalar
DOCUMENT_REGISTRY = ValidatorRegistry((SCALAR_COMPARISON, *(
    Validator(f"core.{name}", 1, parameters, len(inputs), callback, inputs) for name, parameters, inputs, callback in (
        ("compare_fields", Compare, (_SCALAR, _SCALAR), _compare),
        ("arithmetic", Arithmetic, (_SCALAR, _SCALAR, _SCALAR), _arithmetic),
        ("range", Contract, (_SCALAR, _SCALAR, _SCALAR), _range),
        ("tolerance", Contract, (_SCALAR, _SCALAR, _SCALAR), _tolerance),
        ("require_field", Contract, (_SCALAR,), _present),
        ("require_document", Contract, (PresentDocument,), _present),
        ("link", Contract, (_SCALAR, _SCALAR), _link),
        ("table_compare", TableCompare, (ObservedTable, ObservedTable), _table_compare),
        ("table_total", TableTotal, (ObservedTable, _SCALAR), _table_total),
    )
)))
