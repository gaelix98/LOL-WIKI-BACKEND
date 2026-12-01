"""Data Dragon spell text, read as documented by Riot (developer.riotgames.com/docs/lol).

Riot documents these tooltip placeholders:
- ``{{ eN }}`` → ``effectBurn[N]`` (index 0 is a ``null`` filler, arrays are 1-based);
- ``{{ aN }}`` / ``{{ fN }}`` → ``coeff`` of the ``vars`` entry whose ``key`` matches;
- ``{{ cost }}`` → ``costBurn`` (the ``resource`` field names the variable used for the cost).
``{{ abilityresourcename }}`` is the champion resource type (``partype``).

Every other placeholder (e.g. ``{{ basedamage }}``) is not published by Data Dragon: it is kept
verbatim so that readers can see a value is missing instead of an invented one.
"""

import re

from bs4 import BeautifulSoup

PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_ICON = re.compile(r"%i:[^%\s]+%")
_BREAK = re.compile(r"<br\s*/?>", re.I)


def _number(value) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def _coeff(value) -> str:
    values = value if isinstance(value, list) else [value]
    return "/".join(_number(v) for v in values)


def resolve(text: str, spell: dict, resource_name: str = "") -> str:
    """Replace the placeholders Riot documents; keep unknown ones as ``{{ name }}``."""
    effect = spell.get("effectBurn") or []
    variables = {var.get("key"): var.get("coeff") for var in spell.get("vars") or []
                 if isinstance(var, dict)}

    def substitute(match: re.Match) -> str:
        name = match[1]
        if (number := re.fullmatch(r"e(\d+)", name)) and int(number[1]) < len(effect):
            value = effect[int(number[1])]
            if value is not None:
                return str(value)
        elif re.fullmatch(r"[af]\d+", name) and variables.get(name) is not None:
            return _coeff(variables[name])
        elif name == "cost" and spell.get("costBurn") is not None:
            return str(spell["costBurn"])
        elif name == "abilityresourcename" and resource_name:
            return resource_name
        return "{{ " + name + " }}"

    return PLACEHOLDER.sub(substitute, text)


def unresolved(text: str) -> list[str]:
    """Placeholders left in an already resolved text, in order of first appearance."""
    return list(dict.fromkeys(PLACEHOLDER.findall(text)))


def clean_lines(text: str) -> str:
    """HTML → plain text keeping ``<br>`` line breaks; icon markers like ``%i:OnHit%`` dropped."""
    text = _ICON.sub("", _BREAK.sub("\n", text))
    plain = BeautifulSoup(text, "html.parser").get_text("")
    lines = (re.sub(r"[ \t\xa0]+", " ", line).strip() for line in plain.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def tooltip(spell: dict, resource_name: str = "") -> str:
    return clean_lines(resolve(spell.get("tooltip", ""), spell, resource_name))
