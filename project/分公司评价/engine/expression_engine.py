"""Allow-listed Decimal expression interpreter for B1 derived evaluation items."""
from __future__ import annotations

from decimal import Decimal, DecimalException
from functools import reduce
from operator import add, mul, sub, truediv
from .scoring import EvaluationError, _decimal


class ExpressionEngine:
    # Operators are reusable engine capabilities, never business-item identifiers.
    OPERATORS = {
        "ADD": (2, None, lambda values: reduce(add, values)),
        "SUBTRACT": (2, 2, lambda values: sub(*values)),
        "MULTIPLY": (2, None, lambda values: reduce(mul, values)),
        "DIVIDE": (2, 2, lambda values: truediv(*values)),
    }
    MAX_DEPTH = 32
    MAX_NODES = 256

    def _walk(self, node, resolve, refs, counter, depth):
        counter[0] += 1
        if depth > self.MAX_DEPTH or counter[0] > self.MAX_NODES:
            raise EvaluationError("表达式超出深度或节点数量限制")
        if not isinstance(node, dict):
            raise EvaluationError("表达式节点必须是对象")
        keys = set(node)
        if keys == {"literal"}:
            return _decimal(node["literal"], "表达式常量")
        if keys == {"data_input_ref", "time_role"}:
            ref, role = node["data_input_ref"], node["time_role"]
            if not isinstance(ref, str) or not ref or not isinstance(role, str) or not role:
                raise EvaluationError("基础输入引用或时间角色无效")
            refs.add((ref, role))
            return None if resolve is None else _decimal(resolve(ref, role), f"{ref}/{role}")
        if keys != {"operator", "operands"}:
            raise EvaluationError("未知表达式节点结构")
        op, operands = node["operator"], node["operands"]
        if not isinstance(op, str) or op not in self.OPERATORS:
            raise EvaluationError("不支持的计算操作符")
        minimum, maximum, execute = self.OPERATORS[op]
        if not isinstance(operands, list) or len(operands) < minimum or (
                maximum is not None and len(operands) > maximum):
            raise EvaluationError(f"{op}: 操作数数量无效")
        values = [self._walk(child, resolve, refs, counter, depth + 1) for child in operands]
        if resolve is None:
            return None
        if op == "DIVIDE" and values[1] == 0:
            raise EvaluationError("表达式除数为0")
        try:
            return _decimal(execute(values), f"{op} 结果")
        except DecimalException:
            raise EvaluationError(f"{op} 数值运算失败") from None

    def references(self, expression):
        refs = set()
        self._walk(expression, None, refs, [0], 0)
        return refs

    def evaluate(self, expression, resolve):
        if not callable(resolve):
            raise EvaluationError("表达式缺少数据解析器")
        return self._walk(expression, resolve, set(), [0], 0)

