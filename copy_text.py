"""Загрузка редактируемых реплик и банка фраз."""
import tomllib
from pathlib import Path


with Path(__file__).with_name("texts.toml").open("rb") as file:
    _texts = tomllib.load(file)


def t(key, **values):
    section, name = key.split(".", 1)
    try:
        return _texts[section][name].format(**values)
    except (KeyError, ValueError, IndexError, AttributeError) as error:
        raise ValueError(f"texts.toml: проверьте шаблон [{section}] {name}") from error


def secret_phrases():
    return tuple(_texts["secrets"]["phrases"])
