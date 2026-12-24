"""An imported R-OSSE Rectangle whose depth varies around the mouth."""
import numpy as np
import pytest

from hornlab_mesher.config_builder import build_geometry_params
from hornlab_mesher.profile_sampling import build_point_grid_arrays
from server.design.schema import DesignConfig
from server.design.text_import import TEXT_IMPORT_VERSION
from server.design.textcfg import TextConfigError, parse, serialize
from server.preview.translate import design_to_mesher_config

SAVED = '; Waveguide Generator geometry-interpretation: ath-2026-09a-v3\n'


def _text(variation, extra=''):
    return f"""R-OSSE = {{
R = 150 - {variation}*cos(p)^2
r0 = 12.7
a0 = 10
a = 50
k = 1
r = 0.4
b = 0.2
m = 0.85
q = 3.4
}}
Morph.TargetShape = 1
Morph.TargetWidth = 320
Morph.TargetHeight = 320
Morph.CornerRadius = 20
Mesh.AngularSegments = 32
Mesh.LengthSegments = 20
ABEC.SimType = 2
{extra}"""


def _grid(design):
    return build_point_grid_arrays(build_geometry_params(design_to_mesher_config(design))[0])['inner_grid']


def _width(design):
    return float(np.ptp(_grid(design)[..., 0]))


def test_small_variation_builds_aths_wall():
    # ATH V2026-09a reports this device as 365.30 x 365.13 mm.
    design = parse(_text(2)).design
    assert design.root.text_import_version == TEXT_IMPORT_VERSION
    for copy in (design, parse(serialize(design)).design,
                 DesignConfig.model_validate_json(design.model_dump_json())):
        assert _width(copy) == pytest.approx(365.30, abs=0.01)


@pytest.mark.parametrize('text,reason', [
    (_text(20), 'ATH builds no rectangle unless the depth rounds to the same whole millimetre everywhere'),
    (_text(2, 'Rot = 3\n'), 'a match with ATH has not been shown together with “Rot”'),
    (_text(2, 'Throat.Ext.Length = 8\n'), 'a match with ATH has not been shown together with “Throat.Ext.Length”'),
    (_text(2, 'Slot.Length = 4\n'), 'a match with ATH has not been shown together with “Slot.Length”'),
    (_text(2).replace('CornerRadius = 20', 'CornerRadius = 0'), 'together with “Morph.CornerRadius = 0”'),
])
def test_unmatched_rectangle_is_refused_with_the_reason(text, reason):
    with pytest.raises(TextConfigError) as refused:
        parse(text)
    assert 'This R-OSSE rectangle was not imported.' in str(refused.value)
    assert reason in str(refused.value)


@pytest.mark.parametrize('variation', [2, 20])
def test_saved_v3_design_keeps_its_wall_and_stamp(variation):
    design = parse(SAVED + _text(variation)).design
    for copy in (design, parse(serialize(design)).design):
        assert copy.root.text_import_version == 'ath-2026-09a-v3'
        assert _width(copy) == pytest.approx(320, abs=1e-6)
