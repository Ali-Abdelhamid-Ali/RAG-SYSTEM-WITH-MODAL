"""Mirrors `scr/DB/models/training_example.py` structural contract."""
from scr.DB.models.training_example import TrainingExample


def test_training_example_columns_support_reviewable_exports() -> None:
    assert {"dataset_version", "eligible", "review_state", "review_version", "completion_snapshot"} <= set(TrainingExample.__table__.c.keys())
