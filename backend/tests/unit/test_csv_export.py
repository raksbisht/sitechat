import pytest

from app.core.csv_export import csv_cell


@pytest.mark.parametrize("value", ["=1+1", "+a@example.com", "-2", "@SUM(A1)", "\t=1", "\r=1"])
def test_formulas_become_text(value):
    assert csv_cell(value) == "'" + value


@pytest.mark.parametrize("value", ["Ann", "ann@example.com", "", None, 5, "a=b"])
def test_everything_else_stays_as_it_is(value):
    assert csv_cell(value) == value
