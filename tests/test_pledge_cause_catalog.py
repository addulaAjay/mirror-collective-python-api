"""The Mirror Pledge cause catalog (data/pledge/causes.v1.yaml).

The catalog is the closed set of cause *categories* — one per icon in the
Figma "Component 7" set (women+child, human rights, education,
environmental, animal welfare, cancer ribbon, mental). Partner
organisations are NOT catalog data: they are chosen per cycle and stored on
the cycle with their agreement reference.
"""

import pytest

from src.app.core.exceptions import ConfigLoadError
from src.app.services.pledge import cause_catalog
from src.app.services.pledge.cause_catalog import load_cause_catalog
from src.app.services.reflection import _config_io

# Ids match the app's CauseIconType so the client can render the icon.
EXPECTED_IDS = {
    "women-children",
    "human-rights",
    "education",
    "environment",
    "animal-welfare",
    "women-cancer",
    "mental-health",
}


@pytest.fixture(autouse=True)
def _fresh_cache():
    _config_io.clear_all_loader_caches()
    yield
    _config_io.clear_all_loader_caches()


def test_bundled_catalog_has_the_seven_figma_causes():
    catalog = load_cause_catalog()
    assert catalog.version == 1
    assert {c.cause_id for c in catalog.causes} == EXPECTED_IDS


def test_each_cause_maps_to_a_figma_icon_variant():
    icons = {c.icon for c in load_cause_catalog().causes}
    assert icons == {
        "women+child",
        "human rights",
        "education",
        "environmental",
        "animal welfare",
        "cancer ribbon",
        "mental",
    }


def test_figma_copy_is_verbatim_where_figma_has_it():
    by_id = load_cause_catalog().by_id()
    assert by_id["mental-health"].name == "Mental Health"
    assert by_id["mental-health"].description == (
        "Promoting awareness, reducing stigma, and expanding access to mental "
        "health support."
    )
    assert by_id["animal-welfare"].description == (
        "Advocating for kindness, protection, and ethical treatment of animals "
        "across all environments."
    )
    assert by_id["women-cancer"].description == (
        "Supporting research, early detection, and compassionate care to help "
        "women navigate cancer."
    )


def test_no_partner_data_in_the_catalog():
    raw = (_config_io._REPO_ROOT / cause_catalog._DEFAULT_RELATIVE_PATH).read_text()
    for word in ("partner", "Substance Abuse", "Best Friends", "SHARE Cancer"):
        assert word not in raw


def test_get_unknown_cause_raises_key_error():
    with pytest.raises(KeyError):
        load_cause_catalog().get("not-a-cause")


def _write(tmp_path, body: str, monkeypatch):
    path = tmp_path / "causes.yaml"
    path.write_text(body)
    monkeypatch.setenv(cause_catalog._ENV_VAR, str(path))


def test_duplicate_ids_fail_at_load(tmp_path, monkeypatch):
    _write(
        tmp_path,
        """
version: 1
causes:
  - {cause_id: education, icon: education, name: Education}
  - {cause_id: education, icon: education, name: Education again}
""",
        monkeypatch,
    )
    with pytest.raises(ConfigLoadError, match="duplicate"):
        load_cause_catalog()


def test_malformed_id_fails_at_load(tmp_path, monkeypatch):
    _write(
        tmp_path,
        """
version: 1
causes:
  - {cause_id: "Bad Id", icon: education, name: Education}
""",
        monkeypatch,
    )
    with pytest.raises(ConfigLoadError):
        load_cause_catalog()


def test_unknown_icon_fails_at_load(tmp_path, monkeypatch):
    _write(
        tmp_path,
        """
version: 1
causes:
  - {cause_id: education, icon: rocket, name: Education}
""",
        monkeypatch,
    )
    with pytest.raises(ConfigLoadError):
        load_cause_catalog()


def test_partner_fields_are_rejected(tmp_path, monkeypatch):
    _write(
        tmp_path,
        """
version: 1
causes:
  - {cause_id: education, icon: education, name: Education, partner_name: X}
""",
        monkeypatch,
    )
    with pytest.raises(ConfigLoadError):
        load_cause_catalog()
