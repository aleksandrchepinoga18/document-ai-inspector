"""Public interface for deterministic evaluation of structured facts."""

from backend.rule_engine.contracts import Decision, Evaluation, Fact
from backend.rule_engine.engine import CompiledProgram, compile_program, evaluate_program
from backend.rule_engine.validators import SCALAR_COMPARISON, Validator, ValidatorRegistry

__all__ = [
    "CompiledProgram", "Decision", "Evaluation", "Fact", "SCALAR_COMPARISON",
    "Validator", "ValidatorRegistry", "compile_program", "evaluate_program",
]
