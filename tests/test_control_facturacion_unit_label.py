from pathlib import Path


SOURCE = (Path(__file__).parents[1] / "static/js/control_facturacion.js").read_text(encoding="utf-8")


def test_sat_unit_label_is_shortened_before_product_save():
    assert "function shortSatUnitLabel(value)" in SOURCE
    assert "field('unidad','Unidad'" not in SOURCE
    assert "values.unidad=shortSatUnitLabel(satUnit[1])" in SOURCE
