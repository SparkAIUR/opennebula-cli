"""Safe OpenNebula template parsing, vector merging, and diff preview helpers."""

from __future__ import annotations

import difflib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from opennebula_cli.sdk.exceptions import ApiError
from opennebula_cli.sdk.models.common import UpdatePreview

VM_UPDATECONF_SECTIONS: tuple[str, ...] = (
    "OS",
    "FEATURES",
    "INPUT",
    "GRAPHICS",
    "VIDEO",
    "RAW",
    "CPU_MODEL",
    "CONTEXT",
    "BACKUP_CONFIG",
)


@dataclass(slots=True, frozen=True)
class UpdatePlan:
    """Validated update mode, rendered payload, and change preview."""

    mode: str
    update_type: int
    payload: str
    diff: str
    changes: dict[str, list[str]]


def _quote_value(value: object) -> str:
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _strip_comments(text: str) -> str:
    lines: list[str] = []
    current_line: list[str] = []
    in_quotes = False
    escaped = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\r" and not in_quotes:
            idx += 1
            continue
        if escaped:
            current_line.append(ch)
            escaped = False
            idx += 1
            continue
        if ch == "\\" and in_quotes:
            current_line.append(ch)
            escaped = True
            idx += 1
            continue
        if ch == '"':
            in_quotes = not in_quotes
            current_line.append(ch)
            idx += 1
            continue
        if ch == "#" and not in_quotes:
            while idx < length and text[idx] != "\n":
                idx += 1
            continue
        if ch == "\n":
            if in_quotes:
                current_line.append(ch)
            else:
                cleaned = "".join(current_line).strip()
                if cleaned:
                    lines.append(cleaned)
                current_line = []
            idx += 1
            continue
        current_line.append(ch)
        idx += 1
    if current_line:
        if in_quotes:
            lines.append("".join(current_line))
        else:
            cleaned = "".join(current_line).strip()
            if cleaned:
                lines.append(cleaned)
    return "\n".join(lines)


def _unquote(token: str) -> str:
    stripped = token.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        inner = stripped[1:-1]
        out: list[str] = []
        idx = 0
        while idx < len(inner):
            ch = inner[idx]
            if ch == "\\" and idx + 1 < len(inner) and inner[idx + 1] in {"\\", '"'}:
                out.append(inner[idx + 1])
                idx += 2
                continue
            out.append(ch)
            idx += 1
        return "".join(out)
    if len(stripped) >= 2 and stripped[0] == "'" and stripped[-1] == "'":
        return stripped[1:-1]
    return stripped


def _split_top_level(text: str, separator: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            buf.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            continue
        if not in_quotes:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth = max(0, depth - 1)
            elif ch == separator and depth == 0:
                piece = "".join(buf).strip()
                if piece:
                    parts.append(piece)
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _read_balanced(text: str, start: int) -> tuple[str, int]:
    """Read a `[ ... ]` block starting at `start` (pointing to `[`) and return (inner, next_idx)."""

    in_quotes = False
    escaped = False
    depth = 0
    idx = start
    inner_start = start + 1
    while idx < len(text):
        ch = text[idx]
        if escaped:
            escaped = False
        elif ch == "\\" and in_quotes:
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return text[inner_start:idx], idx + 1
        idx += 1
    raise ApiError("Malformed OpenNebula template: unmatched '[' in vector attribute.")


def _parse_vector_body(body: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for entry in _split_top_level(body, ","):
        if "=" not in entry:
            continue
        key_raw, _, val_raw = entry.partition("=")
        key = key_raw.strip().upper()
        if key:
            result[key] = _unquote(val_raw)
    return result


def parse_one_template(text: str) -> dict[str, Any]:
    """Parse an OpenNebula `.one` template string into a normalized dictionary."""

    cleaned = _strip_comments(text)
    parsed: dict[str, Any] = {}
    idx = 0
    length = len(cleaned)
    while idx < length:
        while idx < length and cleaned[idx] in " \t\r\n,":
            idx += 1
        if idx >= length:
            break
        eq_idx = cleaned.find("=", idx)
        if eq_idx == -1:
            break
        key = cleaned[idx:eq_idx].strip().upper()
        val_idx = eq_idx + 1
        while val_idx < length and cleaned[val_idx] in " \t\r\n":
            val_idx += 1
        if val_idx >= length:
            value: Any = ""
            idx = length
        elif cleaned[val_idx] == "[":
            body, idx = _read_balanced(cleaned, val_idx)
            value = _parse_vector_body(body)
        elif cleaned[val_idx] == '"':
            end = val_idx + 1
            escaped = False
            while end < length:
                ch = cleaned[end]
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    end += 1
                    break
                end += 1
            value = _unquote(cleaned[val_idx:end])
            idx = end
        else:
            end = val_idx
            while end < length and cleaned[end] not in "\r\n":
                end += 1
            value = _unquote(cleaned[val_idx:end])
            idx = end
        if not key:
            continue
        if key in parsed:
            existing = parsed[key]
            if isinstance(existing, list):
                existing.append(value)
            else:
                parsed[key] = [existing, value]
        else:
            parsed[key] = value
    return parsed


def parse_set_expressions(
    set_items: Sequence[str],
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Parse repeatable `--set KEY=VALUE` and `--set SECTION.KEY=VALUE` arguments."""

    scalars: dict[str, str] = {}
    vectors: dict[str, dict[str, str]] = {}
    for raw in set_items:
        key_part, separator, value = raw.partition("=")
        if not separator or not key_part.strip():
            raise ApiError(
                f"Invalid --set expression '{raw}'. Expected KEY=VALUE or SECTION.KEY=VALUE."
            )
        key_clean = key_part.strip()
        if "." in key_clean:
            section_name, _, subkey = key_clean.partition(".")
            section_upper = section_name.strip().upper()
            subkey_upper = subkey.strip().upper()
            if not section_upper or not subkey_upper:
                raise ApiError(
                    f"Invalid --set expression '{raw}'. Expected SECTION.KEY=VALUE."
                )
            vectors.setdefault(section_upper, {})[subkey_upper] = value
        else:
            scalars[key_clean.upper()] = value
    return scalars, vectors


def render_one_template(mapping: Mapping[str, Any]) -> str:
    """Render a mapping into canonical OpenNebula `.one` template syntax."""

    lines: list[str] = []
    for key, value in mapping.items():
        if value is None:
            continue
        upper_key = str(key).upper()
        if isinstance(value, Mapping):
            attrs = ", ".join(
                f"{str(subk).upper()} = {_quote_value(subv)}"
                for subk, subv in value.items()
                if subv is not None
            )
            lines.append(f"{upper_key} = [ {attrs} ]")
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    attrs = ", ".join(
                        f"{str(subk).upper()} = {_quote_value(subv)}"
                        for subk, subv in item.items()
                        if subv is not None
                    )
                    lines.append(f"{upper_key} = [ {attrs} ]")
                elif item is not None:
                    lines.append(f"{upper_key} = {_quote_value(item)}")
        else:
            lines.append(f"{upper_key} = {_quote_value(value)}")
    return ("\n".join(lines) + "\n") if lines else ""


def merge_template_dicts(
    base: Mapping[str, Any],
    patch: Mapping[str, Any],
    *,
    merge_vectors: bool,
) -> dict[str, Any]:
    """Merge `patch` onto `base`, optionally merging nested vector dictionaries."""

    merged: dict[str, Any] = {}
    for k, v in base.items():
        upper_k = str(k).upper()
        if isinstance(v, Mapping):
            merged[upper_k] = dict(v)
        elif isinstance(v, list):
            merged[upper_k] = [dict(item) if isinstance(item, Mapping) else item for item in v]
        else:
            merged[upper_k] = v
    for key_raw, value in patch.items():
        key = str(key_raw).upper()
        existing = merged.get(key)
        if merge_vectors and isinstance(value, Mapping) and isinstance(existing, Mapping):
            combined = {str(sk).upper(): sv for sk, sv in existing.items()}
            for subk, subv in value.items():
                combined[str(subk).upper()] = subv
            merged[key] = combined
        elif merge_vectors and isinstance(value, Mapping) and isinstance(existing, list):
            if len(existing) == 1 and isinstance(existing[0], Mapping):
                combined = {str(sk).upper(): sv for sk, sv in existing[0].items()}
                for subk, subv in value.items():
                    combined[str(subk).upper()] = subv
                merged[key] = combined
            elif len(existing) > 1:
                raise ApiError(
                    f"Cannot merge single vector '{key}' into repeated section "
                    f"({len(existing)} entries); provide full '{key}' sections "
                    "in a template file instead."
                )
            else:
                merged[key] = {str(sk).upper(): subv for sk, subv in value.items()}
        elif isinstance(value, Mapping):
            merged[key] = {str(sk).upper(): subv for sk, subv in value.items()}
        else:
            merged[key] = value
    return merged


def _flatten_keys(mapping: Mapping[str, Any]) -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in mapping.items():
        upper_key = str(key).upper()
        if isinstance(value, Mapping):
            for subk, subv in value.items():
                flat[f"{upper_key}.{str(subk).upper()}"] = str(subv)
        elif isinstance(value, list):
            flat[upper_key] = repr(value)
        elif value is not None:
            flat[upper_key] = str(value)
    return flat


def _compute_changes(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, list[str]]:
    before_flat = _flatten_keys(before)
    after_flat = _flatten_keys(after)
    added = sorted(k for k in after_flat if k not in before_flat)
    removed = sorted(k for k in before_flat if k not in after_flat)
    updated = sorted(
        k for k in after_flat if k in before_flat and before_flat[k] != after_flat[k]
    )
    return {"added": added, "updated": updated, "removed": removed}


def _normalized_section(section_data: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in section_data.items():
        upper_key = str(key).upper()
        if isinstance(value, Mapping):
            normalized[upper_key] = {str(sk).upper(): sv for sk, sv in value.items()}
        elif isinstance(value, list):
            normalized[upper_key] = [
                {str(sk).upper(): sv for sk, sv in item.items()}
                if isinstance(item, Mapping)
                else item
                for item in value
            ]
        else:
            normalized[upper_key] = value
    return normalized


def build_update_plan(
    *,
    resource: str,
    resource_id: int,
    action: str,
    current_section: Mapping[str, Any] | None,
    managed_sections: tuple[str, ...] | None,
    raw_text: str | None,
    set_items: Sequence[str],
    append: bool = False,
    merge: bool = False,
    patch: bool = False,
    replace: bool = False,
    merge_vectors_on_patch: bool = False,
) -> UpdatePlan:
    """Validate update flags, guard against accidental wipes, and build payload + diff."""

    merge_requested = append or merge or patch
    if replace and merge_requested:
        raise ApiError("Cannot combine --replace with --append, --merge, or --patch.")
    if (raw_text is None or not raw_text.strip()) and not set_items:
        raise ApiError("Provide a template file, stdin, or at least one --set KEY=VALUE.")

    scalars, vectors = parse_set_expressions(set_items)
    parsed_raw = parse_one_template(raw_text) if raw_text and raw_text.strip() else {}
    patch_dict = merge_template_dicts(parsed_raw, {**scalars, **vectors}, merge_vectors=True)

    current_norm = _normalized_section(current_section or {})
    baseline = (
        {k: v for k, v in current_norm.items() if k in managed_sections or k in patch_dict}
        if managed_sections is not None
        else current_norm
    )

    if replace:
        mode = "replace"
        update_type = 0
    elif merge_requested or bool(set_items):
        mode = "merge"
        update_type = 1
    else:
        # File/stdin supplied with neither --append/--merge/--patch nor --replace:
        # fail fast if existing managed sections/keys would be deleted by OpenNebula replace mode.
        candidates = (
            [sec for sec in managed_sections if sec in baseline and baseline[sec]]
            if managed_sections is not None
            else [k for k, v in baseline.items() if v not in (None, "", {}, [])]
        )
        omitted = [sec for sec in candidates if sec not in patch_dict]
        if omitted:
            listed = ", ".join(omitted)
            raise ApiError(
                f"Refusing implicit replace on {resource} {resource_id}: "
                f"omitted sections would be deleted ({listed}). "
                "Pass --append/--merge to preserve existing configuration, "
                "or --replace to overwrite explicitly."
            )
        mode = "replace"
        update_type = 0

    if mode == "replace":
        after_state = dict(patch_dict)
        if raw_text and raw_text.strip() and not set_items:
            payload = raw_text if raw_text.endswith("\n") else f"{raw_text}\n"
        else:
            payload = render_one_template(patch_dict)
    else:
        # Merge mode (`update_type = 1`)
        if merge_vectors_on_patch and (patch or merge or bool(vectors)):
            # Client-side read-merge-write for touched vector sections (e.g. template update)
            touched_payload = merge_template_dicts(
                {k: v for k, v in baseline.items() if k in patch_dict},
                patch_dict,
                merge_vectors=True,
            )
            payload = render_one_template(touched_payload)
            after_state = merge_template_dicts(baseline, touched_payload, merge_vectors=True)
        else:
            if raw_text and raw_text.strip() and not set_items:
                payload = raw_text if raw_text.endswith("\n") else f"{raw_text}\n"
            else:
                payload = render_one_template(patch_dict)
            after_state = merge_template_dicts(
                baseline,
                patch_dict,
                merge_vectors=not merge_vectors_on_patch,
            )

    before_rendered = render_one_template(baseline)
    after_rendered = render_one_template(after_state)
    diff_lines = list(
        difflib.unified_diff(
            before_rendered.splitlines(keepends=True),
            after_rendered.splitlines(keepends=True),
            fromfile=f"{resource}-{resource_id}-before.one",
            tofile=f"{resource}-{resource_id}-after.one",
        )
    )
    return UpdatePlan(
        mode=mode,
        update_type=update_type,
        payload=payload,
        diff="".join(diff_lines),
        changes=_compute_changes(baseline, after_state),
    )


def preview_from_plan(
    *,
    resource: str,
    resource_id: int,
    action: str,
    plan: UpdatePlan,
    dry_run: bool,
) -> UpdatePreview:
    """Create a serializable UpdatePreview from an UpdatePlan."""

    return UpdatePreview(
        resource=resource,
        id=resource_id,
        action=action,
        mode=plan.mode,
        dry_run=dry_run,
        payload=plan.payload,
        diff=plan.diff,
        changes=plan.changes,
    )
