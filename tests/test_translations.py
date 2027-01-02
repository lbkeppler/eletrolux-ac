# tests/test_translations.py
import json
from pathlib import Path

BASE = Path(__file__).parent.parent / "custom_components" / "electrolux_ac"


def test_en_translations_cover_keys():
    data = json.loads((BASE / "translations" / "en.json").read_text(encoding="utf-8"))
    # config flow
    assert "user" in data["config"]["step"]
    assert "reauth_confirm" in data["config"]["step"]
    assert data["config"]["error"]["invalid_auth"]
    assert data["config"]["error"]["cannot_connect"]
    assert data["config"]["abort"]["already_configured"]
    assert data["config"]["abort"]["reauth_successful"]
    # entities
    ent = data["entity"]
    assert ent["sensor"]["ambient_temperature"]["name"]
    assert ent["sensor"]["filter_state"]["state"]["good"]
    assert ent["switch"]["sleep_mode"]["name"]
    assert ent["switch"]["display_light"]["name"]
    assert ent["binary_sensor"]["connectivity"]["name"]


def test_both_languages_cover_the_same_config_and_exception_keys():
    langs = {
        lang: json.loads((BASE / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
        for lang in ("en", "pt-BR")
    }
    for section in ("config", "exceptions"):
        assert json.dumps(_keys(langs["en"][section])) == json.dumps(_keys(langs["pt-BR"][section]))
    assert set(langs["en"]["config"]["step"]["user"]["data"]) == {"username", "password", "country"}
    assert "options" not in langs["en"]


def _keys(node):
    if isinstance(node, dict):
        return {k: _keys(v) for k, v in sorted(node.items())}
    return None


def test_ptbr_translations_valid_json():
    data = json.loads((BASE / "translations" / "pt-BR.json").read_text(encoding="utf-8"))
    assert "config" in data and "entity" in data


def test_icons_valid_json():
    data = json.loads((BASE / "icons.json").read_text(encoding="utf-8"))
    assert "entity" in data


def test_climate_fan_and_swing_modes_translated():
    """Every fan/swing token the climate entity can expose has a label + icon."""
    tokens = {"auto", "low", "medium", "high", "turbo"}
    for lang in ("en", "pt-BR"):
        data = json.loads((BASE / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
        attrs = data["entity"]["climate"]["air_conditioner"]["state_attributes"]
        assert set(attrs["fan_mode"]["state"]) == tokens
        assert set(attrs["swing_mode"]["state"]) == {"on", "off"}
    icons = json.loads((BASE / "icons.json").read_text(encoding="utf-8"))
    fan_icons = icons["entity"]["climate"]["air_conditioner"]["state_attributes"]["fan_mode"]["state"]
    assert set(fan_icons) == tokens
