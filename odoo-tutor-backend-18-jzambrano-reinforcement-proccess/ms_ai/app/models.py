from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class ExpectedAction(BaseModel):
    model: str
    action: str
    metadata: Optional[Dict[str, Any]] = None


class ExerciseStep(BaseModel):
    step_id: str
    step_order: int
    instruction: str
    expected_action: ExpectedAction
    hints: Optional[List[str]] = None
    validation_rule: Optional[Dict[str, Any]] = None


class Exercise(BaseModel):
    exercise_id: str
    module: str
    goal: str
    odoo_version: str
    steps: List[ExerciseStep]
    success_criteria: Optional[List[str]] = None
    created_at: Optional[str] = None


class ChatResponse(BaseModel):
    response: str
    exercise_id: Optional[str] = None
    current_step: Optional[int] = None
    fallback: Optional[bool] = None
    interaction_id: Optional[str] = None
    timestamp: Optional[float] = None
    status: Optional[str] = None


class OdooContext(BaseModel):
    model: Optional[str] = None
    view: Optional[str] = None
    mode: Optional[str] = None


class ValidateExerciseResponse(BaseModel):
    valid: bool
    message: str
    errors: Optional[List[str]] = None
