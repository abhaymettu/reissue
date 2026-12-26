"""Read complete local policy snapshots. No markup expansion or expression evaluation."""

import json
import re
from pathlib import Path

from .model import Range, Rule, label


_WORD = r"\w+(?:[.-]\w+)*"
_INT = r"-?[0-9]+"
_DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_COND = re.compile(rf"(?P<key>{_WORD})(?:(?P<eq>=)(?P<val>{_WORD})|\s*(?P<op>>=|<=|>|<)\s*(?P<num>{_INT}))")
_SENTENCE = re.compile(
    rf"(?P<key>{_WORD}): For (?P<kind>{_WORD})"
    rf"(?: on (?P<start>{_DAY})(?: through (?P<end>{_DAY}))?)?"
    rf"(?: when (?P<conditions>[^,]+))?"
    rf", issue (?P<outcome>{_WORD})"
    r"(?: at priority (?P<priority>-?[0-9]+))?"
    rf"(?: active on (?P<since>{_DAY})(?: through (?P<until>{_DAY}))?)?\."
)
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _facts(parts):
    when = {}
    bounds: dict[str, list[int | None]] = {}
    for condition in parts:
        match = _COND.fullmatch(condition)
        if not match:
            raise ValueError(
                f"expected a field=value or integer comparison condition, got {condition!r}"
            )
        key = match["key"]
        if match["eq"] is not None:
            if key in when or key in bounds:
                raise ValueError(f"duplicate condition for {key!r}")
            when[key] = match["val"]
            continue
        if key in when:
            raise ValueError(f"duplicate condition for {key!r}")
        op = match["op"]
        num = int(match["num"])
        low, high = bounds.get(key, [None, None])
        if op in (">=", ">"):
            if low is not None:
                raise ValueError(f"duplicate lower bound for {key!r}")
            low = num if op == ">=" else num + 1
        else:
            if high is not None:
                raise ValueError(f"duplicate upper bound for {key!r}")
            high = num if op == "<=" else num - 1
        bounds[key] = [low, high]
    for key, (low, high) in bounds.items():
        when[key] = Range(low, high)
    return dict(sorted(when.items()))


def _sentence(line):
    match = _SENTENCE.fullmatch(line)
    if not match:
        raise ValueError("expected 'key: For kind [on day] [when field=value], issue outcome.'")
    args = match.groupdict()
    conditions = args.pop("conditions")
    args["priority"] = int(args["priority"] or 0)
    for first, last in (("start", "end"), ("since", "until")):
        args[last] = args[last] or args[first]
    return Rule(
        when=_facts(conditions.split(" and ") if conditions else []),
        **{k: v for k, v in args.items() if v is not None},
    )


def _markdown(source):
    # Track other code fences too, so a quoted example inside one stays inert.
    fence = None
    rules = {}
    empty = False
    for line_no, raw in enumerate(source.split("\n"), 1):
        marker = _FENCE.fullmatch(raw)
        if fence is None:
            if marker:
                fence, info = marker.groups()
                opened = line_no
                policy = info.strip() == "reissue"
                if not policy and info.strip().lower().startswith("reissue"):
                    raise ValueError(f"line {line_no}: expected fence marked 'reissue'")
                has_content = False
            continue
        if marker and marker[1].startswith(fence) and not marker[2].strip():
            if policy and not has_content:
                raise ValueError(f"line {opened}: empty policy block, use 'No rules.' to clear")
            fence = None
            continue
        line = raw.strip()
        if not policy or not line:
            continue
        has_content = True
        if empty or (line == "No rules." and rules):
            raise ValueError(f"line {line_no}: 'No rules.' must stand alone")
        if line == "No rules.":
            empty = True
            continue
        try:
            rule = _sentence(line)
            if rule.key in rules:
                raise ValueError(f"duplicate rule {rule.key!r}")
            rules[rule.key] = rule
        except ValueError as exc:
            raise ValueError(f"line {line_no}: {exc}") from exc
    if fence:
        raise ValueError(f"line {opened}: unclosed code fence")
    if not (rules or empty):
        raise ValueError("expected a fenced reissue block")
    return rules


def _reject_constant(value):
    raise ValueError(f"invalid JSON number {value}")


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate JSON key {name!r}")
        result[name] = value
    return result


def _fields(obj, allowed):
    if not isinstance(obj, dict):
        raise ValueError("expected an object")
    extra = obj.keys() - allowed
    if extra:
        raise ValueError(f"unknown field {min(extra)!r}")


_COLUMNS = {
    "Key": "title", "Kind": "select", "Outcome": "select", "Conditions": "multi_select",
    "Priority": "number", "Case dates": "date", "Active dates": "date",
}


def _selection(item):
    _fields(item, {"name", "color", "id"})
    return label(item.get("name"))


def _word(value):
    if not re.fullmatch(_WORD, label(value)):
        raise ValueError(f"expected one identifier, got {value!r}")
    return value


def _value(name, prop):
    kind = _COLUMNS[name]
    _fields(prop, {"id", "type", kind})
    if prop.get("type") != kind or kind not in prop:
        raise ValueError(f"expected a {kind} property")
    data = prop[kind]
    if kind == "title":
        if not isinstance(data, list) or not data:
            raise ValueError("expected title text")
        for part in data:
            _fields(part, {"type", "plain_text", "annotations", "href", "text"})
            if part.get("type") != "text" or not isinstance(part.get("plain_text"), str):
                raise ValueError("expected plain_text from a text fragment")
            if "text" in part:
                _fields(part["text"], {"content", "link"})
                if part["text"].get("content") != part["plain_text"]:
                    raise ValueError("text content differs from plain_text")
        return _word("".join(part["plain_text"] for part in data))
    if kind == "select":
        return _word(_selection(data))
    if kind == "multi_select":
        if not isinstance(data, list):
            raise ValueError("expected a list of conditions")
        return _facts(_selection(item) for item in data)
    if kind == "date" and data is not None:
        _fields(data, {"start", "end", "time_zone"})
        if data.get("time_zone") is not None:
            raise ValueError("expected civil dates without a time zone")
        start = label(data.get("start"))
        return start, start if data.get("end") is None else data["end"]
    return data


def _page(page):
    _fields(page, {"object", "id", "properties", "archived", "in_trash"})
    if page.get("object") != "page" or any(
        page.get(flag, False) is not False for flag in ("archived", "in_trash")
    ):
        raise ValueError("expected an unarchived page")
    props = page.get("properties")
    _fields(props, _COLUMNS.keys())
    values = {}
    for name in _COLUMNS:
        try:
            values[name] = _value(name, props.get(name))
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
    bounds = {}
    if values["Case dates"]:
        bounds["start"], bounds["end"] = values["Case dates"]
    if values["Active dates"]:
        bounds["since"], bounds["until"] = values["Active dates"]
    return Rule(
        values["Key"], values["Kind"], values["Outcome"], values["Conditions"],
        priority=values["Priority"], **bounds,
    )


def _workspace(source):
    data = json.loads(source, object_pairs_hook=_unique, parse_constant=_reject_constant)
    _fields(data, {"object", "results", "has_more", "next_cursor", "empty"})
    pages = data.get("results")
    if data.get("object") != "list" or not isinstance(pages, list):
        raise ValueError("expected a list object with a results array")
    if data.get("has_more") is not False or data.get("next_cursor") is not None:
        raise ValueError("expected a complete export with has_more false and no next cursor")
    if not pages and data.get("empty") is not True:
        raise ValueError("set 'empty' to true to clear all rules")
    if pages and data.get("empty", False) is not False:
        raise ValueError("a nonempty export cannot have 'empty' set to true")
    rules = {}
    ids = set()
    for i, page in enumerate(pages):
        try:
            rule = _page(page)
            if "id" in page:
                key = label(page["id"])
                if key in ids:
                    raise ValueError(f"duplicate page ID {key!r}")
                ids.add(key)
            if rule.key in rules:
                raise ValueError(f"duplicate rule {rule.key!r}")
            rules[rule.key] = rule
        except ValueError as exc:
            raise ValueError(f"results[{i}]: {exc}") from exc
    return rules


def load_rules(path: str | Path) -> tuple[Rule, ...]:
    """Read one UTF-8 Markdown or JSON snapshot in rule key order."""
    path = Path(path)
    reader = {".md": _markdown, ".json": _workspace}.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"{path}: expected a .md or .json file")
    try:
        rules = reader(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return tuple(rules[key] for key in sorted(rules))
