"""Composable scenario blocks (`type: "scenario"`): DAG compilation, inline unpacking, and result aggregation.

A `scenario` step invokes another scenario or reusable building block (`1..N` steps) as a single node.
At `plan` and `run` time, `expand_definition` compiles nested `scenario` steps into a flat, validated
step graph while preserving `<block_id>` as a Richi finalizer step so downstream `needs`,
`{{steps.<block_id>.*}}` templates, `compare`, and `fork` work without extra SQLite tables.
"""
import hashlib
import json
import math
import re
import shlex
import unicodedata

from . import scenario_format, scenario_registry, templating


MAX_INCLUDE_DEPTH = 5
_ESCAPABLE_BRACES_RE = re.compile(r"(\\*)(\{\{|\}\})")


def _escape_template_literal(text):
    """Escape literal text so `templating.parse_template` round-trips it with zero expressions."""
    if not text:
        return ""

    def _repl(match):
        slashes, braces = match.group(1), match.group(2)
        k = len(slashes)
        if braces == "{{":
            return ("\\" * (2 * k + 1)) + "{{"
        if k > 0:
            return ("\\" * (2 * k)) + "}}"
        return "}}"

    return _ESCAPABLE_BRACES_RE.sub(_repl, text)


def _quote_tpl_string(value):
    """Quote a string literal using only escapes accepted by `templating._Scanner`."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    escaped = (
        normalized.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return '"' + escaped + '"'


def _format_number_literal(value, where=None):
    """Format an int/float literal as fixed-point decimal accepted by `templating._Scanner` (`<= 16` digits)."""
    limit = templating.MAX_NUMBER_DIGITS
    if isinstance(value, int):
        digits = str(abs(value))
        if len(digits) > limit:
            raise scenario_format.FormatError(
                f"number literal in condition exceeds {limit} digits", where
            )
        return str(value)
    if not math.isfinite(value):
        raise scenario_format.FormatError("non-finite number literal in condition", where)
    if value == 0.0:
        return "0"
    sign = "-" if value < 0 else ""
    abs_val = abs(value)
    if abs_val >= (10 ** limit):
        raise scenario_format.FormatError(
            f"number literal in condition exceeds {limit} whole digits", where
        )
    whole_len = len(str(int(abs_val))) if abs_val >= 1.0 else 1
    frac_places = max(1, min(limit, limit - max(0, whole_len - 1)))
    fixed = format(abs_val, f".{frac_places}f").rstrip("0").rstrip(".")
    if not fixed or fixed == "0":
        fixed = format(abs_val, f".{limit}f").rstrip("0").rstrip(".")
        if not fixed:
            return "0"
    whole_part, _, frac_part = fixed.partition(".")
    if len(whole_part) > limit or len(frac_part) > limit:
        raise scenario_format.FormatError(
            f"number literal in condition exceeds {limit} digits of precision", where
        )
    return sign + fixed


def _format_literal(value, where=None):
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return _format_number_literal(value, where=where)
    if isinstance(value, str):
        return _quote_tpl_string(value)
    raise scenario_format.FormatError("unsupported literal in template expression", where)


def _format_expression(path_text, filters):
    if not filters:
        return "{{" + path_text + "}}"
    parts = [path_text]
    for name, args in filters:
        if args:
            parts.append(f"{name}({', '.join(_format_literal(a) for a in args)})")
        else:
            parts.append(name)
    return "{{" + " | ".join(parts) + "}}"


def _compose_path_text(base_parts, extra_parts=()):
    all_parts = tuple(base_parts) + tuple(extra_parts)
    out = str(all_parts[0])
    for part in all_parts[1:]:
        if isinstance(part, int):
            out += "[%d]" % part
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", str(part)):
            out += "." + str(part)
        else:
            out += "[%s]" % _quote_tpl_string(str(part))
    return out


def _format_condition_tree(node, where=None):
    kind = node[0]
    if kind == "literal":
        return _format_literal(node[1], where=where)
    if kind == "list":
        return "[" + ", ".join(_format_condition_tree(item, where=where) for item in node[1]) + "]"
    if kind == "path":
        return node[1].text
    if kind == "not":
        return "not (" + _format_condition_tree(node[1], where=where) + ")"
    if kind in ("and", "or"):
        joiner = f" {kind} "
        return joiner.join("(" + _format_condition_tree(child, where=where) + ")" for child in node[1:])
    if kind == "cmp":
        op, left, right = node[1], node[2], node[3]
        return f"({_format_condition_tree(left, where=where)}) {op} ({_format_condition_tree(right, where=where)})"
    raise scenario_format.FormatError("unsupported condition node: " + str(kind), where)


def _make_expanded_step_id(prefix, inner_id, used_ids):
    """Build a deterministic, collision-free `STEP_ID` (`<= 48` chars) for an expanded inner step."""
    direct = f"{prefix}__{inner_id}"
    if len(direct) <= 48 and scenario_format.STEP_ID.fullmatch(direct) and direct not in used_ids:
        used_ids.add(direct)
        return direct
    digest = hashlib.sha256(f"{prefix}/{inner_id}".encode("utf-8")).hexdigest()[:6]
    p_head = prefix[:18].rstrip("_-") or "b"
    i_tail = inner_id[:20].rstrip("_-") or "s"
    cand = f"{p_head}_{digest}__{i_tail}"[:48].rstrip("_-")
    if cand not in used_ids and scenario_format.STEP_ID.fullmatch(cand):
        used_ids.add(cand)
        return cand
    seq = 2
    while True:
        suffix = f"_{seq}"
        alt = cand[: 48 - len(suffix)].rstrip("_-") + suffix
        if alt not in used_ids and scenario_format.STEP_ID.fullmatch(alt):
            used_ids.add(alt)
            return alt
        seq += 1


def _bind_subscenario_inputs(block_step, child_def, parent_inputs, *, secrets_only=False):
    """Validate and classify `block_step.params.inputs` against `child_def.inputs`."""
    block_id = block_step["id"]
    where_base = f"steps.{block_id}.params"
    passed = (block_step.get("params") or {}).get("inputs") or {}
    child_specs = child_def.get("inputs") or {}

    for key in passed:
        if not secrets_only and key not in child_specs:
            raise scenario_format.FormatError(
                f"sub-scenario '{child_def['id']}' does not declare input '{key}'",
                f"{where_base}.inputs.{key}",
            )

    bindings = {}
    for name, spec in child_specs.items():
        spot = f"{where_base}.inputs.{name}"
        ctype = spec["type"]
        if secrets_only:
            if name not in passed:
                continue
            if ctype != "secret":
                raw = passed[name]
                if not isinstance(raw, str) or not any(
                    ex.path.root == "inputs" and len(ex.path.parts) > 1
                    and parent_inputs.get(ex.path.parts[1], {}).get("type") == "secret"
                    for ex in templating.parse_template(raw).expressions()
                ):
                    continue
        if name in passed:
            raw = passed[name]
            if isinstance(raw, str):
                parsed = templating.parse_template(raw)
                exprs = parsed.expressions()
                if not exprs:
                    lit_str = templating.render(parsed, {})
                    if ctype == "secret":
                        if lit_str != "":
                            raise scenario_format.FormatError(
                                f"secret input '{name}' of sub-scenario '{child_def['id']}' cannot be hardcoded; "
                                f"pass a parent secret input reference {{{{inputs.<secret>}}}}",
                                spot,
                            )
                        bindings[name] = ("unbound",)
                        continue
                    if ctype in ("number", "boolean", "multiselect"):
                        raise scenario_format.FormatError(
                            f"input '{name}' of sub-scenario '{child_def['id']}' expects {ctype}, not literal text",
                            spot,
                        )
                    checked = scenario_format.check_input(name, spec, lit_str, spot)
                    if spec.get("required") and checked == "" and spec.get("default") != "":
                        raise scenario_format.FormatError(
                            f"missing required input '{name}' for sub-scenario '{child_def['id']}'",
                            spot,
                        )
                    bindings[name] = ("literal", checked)
                elif parsed.single is not None:
                    single = parsed.single
                    root = single.path.root
                    p_in_spec = parent_inputs.get(single.path.parts[1]) if (root == "inputs" and len(single.path.parts) >= 2) else None
                    p_is_secret = bool(p_in_spec and p_in_spec.get("type") == "secret")
                    if ctype == "secret":
                        if not p_is_secret or single.filters or len(single.path.parts) != 2:
                            raise scenario_format.FormatError(
                                f"secret input '{name}' of sub-scenario '{child_def['id']}' must be bound to a parent secret input {{{{inputs.<secret>}}}}",
                                spot,
                            )
                    elif p_is_secret:
                        raise scenario_format.FormatError(
                            f"secret parent input '{single.path.parts[1]}' cannot be passed to non-secret input '{name}' of '{child_def['id']}'",
                            spot,
                        )
                    if ctype in ("number", "boolean", "multiselect"):
                        if single.filters and not (len(single.filters) == 1 and single.filters[0][0] == "length" and ctype == "number"):
                            raise scenario_format.FormatError(
                                f"input '{name}' ({ctype}) cannot use string filters in {raw}",
                                spot,
                            )
                        if p_in_spec is not None and len(single.path.parts) == 2 and not single.filters:
                            ptype = p_in_spec.get("type")
                            if ctype == "multiselect" and ptype != "multiselect":
                                raise scenario_format.FormatError(
                                    f"multiselect input '{name}' requires a multiselect input or list, not {ptype}",
                                    spot,
                                )
                            if ctype == "boolean" and ptype != "boolean":
                                raise scenario_format.FormatError(
                                    f"boolean input '{name}' requires a boolean input, not {ptype}",
                                    spot,
                                )
                            if ctype == "number" and ptype != "number":
                                raise scenario_format.FormatError(
                                    f"number input '{name}' requires a number input, not {ptype}",
                                    spot,
                                )
                    bindings[name] = ("single_expr", single, p_in_spec.get("type") if p_in_spec else None, p_is_secret)
                else:
                    if ctype not in ("string", "text", "select"):
                        raise scenario_format.FormatError(
                            f"input '{name}' ({ctype}) of sub-scenario '{child_def['id']}' requires a single {{{{path}}}} or {ctype} literal",
                            spot,
                        )
                    for ex in exprs:
                        if ex.path.root == "inputs" and len(ex.path.parts) >= 2:
                            pspec = parent_inputs.get(ex.path.parts[1])
                            if pspec and pspec.get("type") == "secret":
                                raise scenario_format.FormatError(
                                    f"secret parent input '{ex.path.parts[1]}' cannot be interpolated into composite input '{name}'",
                                    spot,
                                )
                    bindings[name] = ("composite_tpl", parsed)
            else:
                if ctype == "secret":
                    raise scenario_format.FormatError(
                        f"secret input '{name}' of sub-scenario '{child_def['id']}' cannot be a literal value",
                        spot,
                    )
                checked = scenario_format.check_input(name, spec, raw, spot)
                if spec.get("required") and checked == [] and spec.get("default") != []:
                    raise scenario_format.FormatError(
                        f"missing required input '{name}' for sub-scenario '{child_def['id']}'",
                        spot,
                    )
                bindings[name] = ("literal", checked)
        elif "default" in spec:
            bindings[name] = ("literal", spec["default"])
        elif spec.get("required"):
            raise scenario_format.FormatError(
                f"missing required input '{name}' for sub-scenario '{child_def['id']}'",
                where_base,
            )
        else:
            bindings[name] = ("unbound",)
    return bindings


def _capture_call_paths(bindings, call_id):
    """References supplied as block arguments use the caller's context at entry."""
    def capture(expr):
        if expr.path.root not in ("agent", "now", "project"):
            return expr
        path = _compose_path_text(("run", "block_context", call_id) + expr.path.parts)
        return expr._replace(path=templating.parse_template("{{" + path + "}}").single.path)

    for name, binding in bindings.items():
        if binding[0] == "single_expr":
            bindings[name] = (binding[0], capture(binding[1]), *binding[2:])
        elif binding[0] == "composite_tpl":
            tpl = binding[1]
            parts = tuple(capture(p) if isinstance(p, templating.Expression) else p for p in tpl.parts)
            bindings[name] = (binding[0], tpl._replace(parts=parts))


def _rewrite_condition_node(node, bindings, id_map, where):
    kind = node[0]
    if kind in ("literal", "list"):
        return node
    if kind == "not":
        return ("not", _rewrite_condition_node(node[1], bindings, id_map, where))
    if kind in ("and", "or"):
        return (kind,) + tuple(_rewrite_condition_node(c, bindings, id_map, where) for c in node[1:])
    if kind == "cmp":
        return (
            "cmp",
            node[1],
            _rewrite_condition_node(node[2], bindings, id_map, where),
            _rewrite_condition_node(node[3], bindings, id_map, where),
        )
    if kind == "path":
        path = node[1]
        parts = path.parts
        if parts[0] == "steps" and len(parts) >= 2 and parts[1] in id_map:
            new_text = _compose_path_text(("steps", id_map[parts[1]]), parts[2:])
            new_path = templating.parse_template("{{" + new_text + "}}").single.path
            return ("path", new_path)
        if bindings is not None and parts[0] == "inputs" and len(parts) >= 2:
            in_name = parts[1]
            b = bindings.get(in_name, ("unbound",))
            bkind = b[0]
            if bkind == "unbound":
                return ("literal", None)
            if bkind == "literal":
                val = b[1]
                if len(parts) == 2:
                    if isinstance(val, list):
                        return ("list", tuple(("literal", x) for x in val))
                    return ("literal", val)
                if len(parts) == 3 and isinstance(parts[2], int):
                    idx = parts[2]
                    return ("literal", val[idx] if isinstance(val, list) and 0 <= idx < len(val) else None)
                return ("literal", None)
            if bkind == "single_expr":
                src_expr = b[1]
                if src_expr.filters:
                    raise scenario_format.FormatError(
                        f"input '{in_name}' passed with template filters cannot be evaluated inside a sub-scenario condition",
                        where,
                    )
                new_text = _compose_path_text(src_expr.path.parts, parts[2:])
                new_path = templating.parse_template("{{" + new_text + "}}").single.path
                return ("path", new_path)
            raise scenario_format.FormatError(
                f"composite template passed for input '{in_name}' cannot be evaluated inside a sub-scenario condition",
                where,
            )
        return node
    return node


def _eval_static_condition(reparsed, where):
    """If `reparsed` has zero runtime paths, evaluate it statically and return `not outcome` (`statically_skipped`)."""
    if reparsed.paths():
        return False
    try:
        return not templating.evaluate(reparsed, {})
    except (templating.TemplateError, ValueError) as exc:
        raise scenario_format.FormatError(str(exc), where) from exc


def _rewrite_condition_str(cond_str, bindings, id_map, where, *, check_static=True):
    try:
        parsed = templating.parse_condition(cond_str)
    except templating.TemplateError as exc:
        raise scenario_format.FormatError(str(exc), where) from exc
    new_tree = _rewrite_condition_node(parsed.tree, bindings, id_map, where)
    rendered = _format_condition_tree(new_tree, where=where)
    if len(rendered) > templating.MAX_CONDITION:
        raise scenario_format.FormatError(
            f"expanded condition exceeds {templating.MAX_CONDITION} characters", where
        )
    try:
        reparsed = templating.parse_condition(rendered)
    except templating.TemplateError as exc:
        raise scenario_format.FormatError(str(exc), where) from exc
    statically_false = _eval_static_condition(reparsed, where) if check_static else False
    return rendered, statically_false


def _rewrite_template_str(tpl_str, bindings, id_map, where, *, field_kind="prose", statically_skipped=False, child_id="", child_step_id="", block_id=""):
    parsed = templating.parse_template(tpl_str)
    if not parsed.expressions():
        return tpl_str

    if field_kind == "matrix" and parsed.single is not None:
        s_expr = parsed.single
        s_parts = s_expr.path.parts
        if s_parts[0] == "steps" and len(s_parts) >= 2 and s_parts[1] in id_map:
            new_text = _compose_path_text(("steps", id_map[s_parts[1]]), s_parts[2:])
            return "{{" + new_text + "}}"
        if bindings is not None and s_parts[0] == "inputs" and len(s_parts) == 2:
            in_name = s_parts[1]
            b = bindings.get(in_name, ("unbound",))
            if b[0] == "literal":
                val = b[1]
                if not isinstance(val, list) or not val:
                    if statically_skipped and isinstance(val, list):
                        return ["_skipped"]
                    raise scenario_format.FormatError(
                        f"matrix input '{in_name}' in sub-scenario '{child_id}' resolved to an empty list",
                        where,
                    )
                return list(val)
            if b[0] == "single_expr":
                src_expr = b[1]
                if src_expr.filters:
                    raise scenario_format.FormatError("a matrix expression cannot use filters", where)
                return "{{" + src_expr.path.text + "}}"
            if b[0] == "unbound" and statically_skipped:
                return ["_skipped"]
            raise scenario_format.FormatError(
                f"sub-scenario '{child_id}' step '{child_step_id}' uses input '{in_name}' as a matrix source; pass a nonempty list or multiselect/list path",
                where,
            )

    if bindings is not None and field_kind == "scenario_input" and parsed.single is not None and not parsed.single.filters:
        s_parts = parsed.single.path.parts
        if bindings is not None and s_parts[0] == "inputs" and len(s_parts) == 2:
            in_name = s_parts[1]
            b = bindings.get(in_name, ("unbound",))
            if b[0] == "literal":
                return b[1]
            if b[0] == "unbound":
                return None

    out_chunks = []
    for part in parsed.parts:
        if isinstance(part, str):
            out_chunks.append(_escape_template_literal(part))
            continue
        expr = part
        parts = expr.path.parts
        if parts[0] == "steps" and len(parts) >= 2 and parts[1] in id_map:
            new_text = _compose_path_text(("steps", id_map[parts[1]]), parts[2:])
            out_chunks.append(_format_expression(new_text, expr.filters))
            continue
        if bindings is None or parts[0] != "inputs" or len(parts) < 2:
            out_chunks.append(_format_expression(expr.path.text, expr.filters))
            continue

        in_name = parts[1]
        b = bindings.get(in_name, ("unbound",))
        bkind = b[0]
        if bkind == "literal":
            single_tpl = templating.Template((expr,), "")
            try:
                rendered_val = templating.render(single_tpl, {"inputs": {in_name: b[1]}})
            except (templating.Unresolved, ValueError) as exc:
                raise scenario_format.FormatError(str(exc), where) from exc
            out_chunks.append(_escape_template_literal(rendered_val))
        elif bkind == "unbound":
            has_default = any(fname == "default" for fname, _ in expr.filters)
            if has_default:
                single_tpl = templating.Template((expr,), "")
                try:
                    rendered_val = templating.render(single_tpl, {"inputs": {}})
                except (templating.Unresolved, ValueError) as exc:
                    raise scenario_format.FormatError(str(exc), where) from exc
                out_chunks.append(_escape_template_literal(rendered_val))
            elif statically_skipped:
                out_chunks.append(_escape_template_literal("''" if field_kind == "command" else "skipped"))
            else:
                raise scenario_format.FormatError(
                    f"sub-scenario '{child_id}' step '{child_step_id}' uses optional input '{in_name}' without a default; "
                    f"pass inputs.{in_name} in step '{block_id}'",
                    f"steps.{block_id}.params",
                )
        elif bkind == "single_expr":
            src_expr = b[1]
            if len(parts) > 2 and src_expr.filters:
                raise scenario_format.FormatError(
                    f"input '{in_name}' passed with filters cannot be indexed in sub-scenario '{child_id}'",
                    where,
                )
            new_text = _compose_path_text(src_expr.path.parts, parts[2:])
            out_chunks.append(_format_expression(new_text, src_expr.filters + expr.filters))
        elif bkind == "composite_tpl":
            src_tpl = b[1]
            if len(parts) > 2:
                raise scenario_format.FormatError(
                    f"composite string input '{in_name}' has no sub-fields in sub-scenario '{child_id}'",
                    where,
                )
            eff_filters = tuple((fn, fa) for fn, fa in expr.filters if fn != "default")
            if not eff_filters:
                for sp in src_tpl.parts:
                    if isinstance(sp, str):
                        out_chunks.append(_escape_template_literal(sp))
                    else:
                        out_chunks.append(_format_expression(sp.path.text, sp.filters))
            elif eff_filters == (("shell", ()),):
                for sp in src_tpl.parts:
                    if isinstance(sp, str):
                        if sp:
                            out_chunks.append(_escape_template_literal(shlex.quote(sp)))
                    else:
                        s_filters = sp.filters if (sp.filters and sp.filters[-1][0] == "shell") else (sp.filters + (("shell", ()),))
                        out_chunks.append(_format_expression(sp.path.text, s_filters))
            else:
                raise scenario_format.FormatError(
                    f"composite string passed for input '{in_name}' cannot be used with filter '{eff_filters[0][0]}' in sub-scenario '{child_id}'",
                    where,
                )
    return "".join(out_chunks)


def _rewrite_child_step(child_step, new_id, id_map, bindings, parent_needs, parent_if, *, block_id, child_id):
    """Clone and rewrite one normalized child step into the parent's step & input coordinate space."""
    step = json.loads(json.dumps(child_step))
    orig_id = step["id"]
    step["id"] = new_id
    where_step = f"steps.{block_id}->{orig_id}"

    child_needs = step.get("needs") or []
    if bindings is None:
        step["needs"] = [id_map.get(n, n) for n in child_needs]
    else:
        step["needs"] = [id_map[n] for n in child_needs] if child_needs else list(parent_needs)

    statically_skipped = False
    eff_if = None
    if "if" in step:
        rewritten_child_if, _ = _rewrite_condition_str(
            step["if"], bindings, id_map, where_step + ".if", check_static=False
        )
        eff_if = f"({parent_if}) and ({rewritten_child_if})" if parent_if else rewritten_child_if
    elif parent_if:
        eff_if = parent_if
    if eff_if is not None:
        if len(eff_if) > templating.MAX_CONDITION:
            raise scenario_format.FormatError(
                f"combined 'if' condition exceeds {templating.MAX_CONDITION} characters", where_step + ".if"
            )
        try:
            reparsed_if = templating.parse_condition(eff_if)
        except templating.TemplateError as exc:
            raise scenario_format.FormatError(str(exc), where_step + ".if") from exc
        statically_skipped = _eval_static_condition(reparsed_if, where_step + ".if")
        step["if"] = eff_if

    kw = {
        "statically_skipped": statically_skipped,
        "child_id": child_id,
        "child_step_id": orig_id,
        "block_id": block_id,
    }
    if "title" in step:
        step["title"] = _rewrite_template_str(
            step["title"], bindings, id_map, where_step + ".title", field_kind="title", **kw
        )

    stype = step["type"]
    params = step.get("params") or {}
    if stype == "instruction" and "text" in params:
        params["text"] = _rewrite_template_str(params["text"], bindings, id_map, where_step + ".params.text", **kw)
    elif stype == "skill" and "instruction" in params:
        params["instruction"] = _rewrite_template_str(
            params["instruction"], bindings, id_map, where_step + ".params.instruction", **kw
        )
    elif stype == "command":
        if "command" in params:
            params["command"] = _rewrite_template_str(
                params["command"], bindings, id_map, where_step + ".params.command", field_kind="command", **kw
            )
        if "cwd" in params:
            params["cwd"] = _rewrite_template_str(
                params["cwd"], bindings, id_map, where_step + ".params.cwd", field_kind="cwd", **kw
            )
    elif stype == "storage":
        if "text" in params:
            params["text"] = _rewrite_template_str(
                params["text"], bindings, id_map, where_step + ".params.text", **kw
            )
        for fld in ("artifact_id", "artifact_type"):
            if fld in params:
                params[fld] = _rewrite_template_str(
                    params[fld], bindings, id_map, f"{where_step}.params.{fld}", **kw
                )
    elif stype == "gate" and "question" in params:
        params["question"] = _rewrite_template_str(
            params["question"], bindings, id_map, where_step + ".params.question", **kw
        )
    elif stype == "checklist" and "items" in params:
        for idx, item in enumerate(params["items"]):
            item["text"] = _rewrite_template_str(
                item["text"], bindings, id_map, f"{where_step}.params.items[{idx}].text", **kw
            )
    elif stype == "memory.recall" and "query" in params:
        params["query"] = _rewrite_template_str(
            params["query"], bindings, id_map, where_step + ".params.query", **kw
        )
    elif stype == "memory.brief" and "question" in params:
        params["question"] = _rewrite_template_str(
            params["question"], bindings, id_map, where_step + ".params.question", **kw
        )
    elif stype == "memory.record":
        for fld in ("title", "summary", "entry_id"):
            if fld in params:
                params[fld] = _rewrite_template_str(
                    params[fld], bindings, id_map, f"{where_step}.params.{fld}", **kw
                )
        for field in ("verified_by", "evidence_from"):
            if params.get(field) in id_map:
                params[field] = id_map[params[field]]
    elif stype == "compare":
        if "step" in params and params["step"] in id_map:
            params["step"] = id_map[params["step"]]
        if "baseline_run" in params:
            params["baseline_run"] = _rewrite_template_str(
                params["baseline_run"], bindings, id_map, where_step + ".params.baseline_run", **kw
            )
    elif stype == "condition" and "expr" in params:
        params["expr"], _ = _rewrite_condition_str(
            params["expr"], bindings, id_map, where_step + ".params.expr", check_static=not statically_skipped
        )
    elif stype == "scenario" and "inputs" in params:
        new_sub_inputs = {}
        for sub_k, sub_v in params["inputs"].items():
            if isinstance(sub_v, str):
                rewritten_v = _rewrite_template_str(
                    sub_v, bindings, id_map, f"{where_step}.params.inputs.{sub_k}",
                    field_kind="scenario_input", **kw,
                )
                if rewritten_v is not None:
                    new_sub_inputs[sub_k] = rewritten_v
            else:
                new_sub_inputs[sub_k] = sub_v
        params["inputs"] = new_sub_inputs

    if "matrix" in step:
        new_matrix = {}
        for mkey, mval in step["matrix"].items():
            if isinstance(mval, str):
                new_matrix[mkey] = _rewrite_template_str(
                    mval, bindings, id_map, f"{where_step}.matrix.{mkey}", field_kind="matrix", **kw
                )
            else:
                new_matrix[mkey] = mval
        step["matrix"] = new_matrix

    if "checks" in step:
        for idx, chk in enumerate(step["checks"]):
            if chk.get("kind") == "file_exists" and isinstance(chk.get("path"), str):
                chk["path"] = _rewrite_template_str(
                    chk["path"], bindings, id_map, f"{where_step}.checks[{idx}].path", **kw
                )
    return step


def _child_sink_ids(steps):
    depended_on = {need for step in steps for need in (step.get("needs") or ())}
    sinks = [step["id"] for step in steps if step["id"] not in depended_on]
    return sinks or [steps[-1]["id"]]


def expand_definition(definition, resolve_scenario, *, parent_scope=None, project_id=None, eval_case=None):
    """Compile nested `type: "scenario"` steps into an expanded, `scenario_format`-validated DAG snapshot.

    Raises:
        LookupError: when a referenced sub-scenario does not exist.
        scenario_format.FormatError / UnsupportedVersion: on cycle, depth > 5, > 100 steps, or invalid bindings.
    """
    steps = definition.get("steps") or ()
    if not any(isinstance(s, dict) and s.get("type") == "scenario" and "_block_steps" not in s for s in steps):
        return definition

    parent_inputs = definition.get("inputs") or {}
    used_ids = {s["id"] for s in steps if isinstance(s, dict) and "id" in s}
    root_key = (parent_scope, project_id if parent_scope == "project" else None, definition["id"])

    def _expand_step_list(cur_steps, call_stack, depth):
        out = []
        for step in cur_steps:
            if step.get("type") != "scenario" or "_block_steps" in step:
                out.append(step)
                continue
            block_id = step["id"]
            params = step.get("params") or {}
            target_id = params["scenario"]
            req_scope = params.get("scope")
            if depth > MAX_INCLUDE_DEPTH:
                raise scenario_format.FormatError(
                    f"scenario nesting exceeds maximum depth of {MAX_INCLUDE_DEPTH} at step '{block_id}'",
                    f"steps.{block_id}.params.scenario",
                )
            if req_scope == "project" and not project_id:
                raise scenario_format.FormatError(
                    f"step '{block_id}' requests project-scoped sub-scenario '{target_id}' and requires --project or --project-path",
                    f"steps.{block_id}.params.scope",
                )
            child_rec = resolve_scenario(target_id, scope=req_scope)
            if child_rec is None:
                raise LookupError(
                    f"Unknown sub-scenario '{target_id}' referenced by step '{block_id}'"
                    + _retired_subscenario_suffix(target_id, req_scope)
                )
            child_scope = child_rec.get("scope")
            child_proj = child_rec.get("project_id") if child_scope == "project" else None
            child_key = (child_scope, child_proj, child_rec["id"])
            if child_key in call_stack or (
                call_stack[0][0] is None and child_rec["id"] == call_stack[0][2] and req_scope is None
            ):
                chain = " -> ".join([it[2] for it in call_stack] + [child_rec["id"]])
                raise scenario_format.FormatError(
                    f"cyclic scenario inclusion: {chain}",
                    f"steps.{block_id}.params.scenario",
                )

            child_def = scenario_format.normalize(child_rec["definition"])
            pins = scenario_format.eval_git_inputs(child_def, eval_case) if eval_case is not None else {}
            if pins:
                # Omitted role inputs inherit the case. Explicit bindings are checked at block entry.
                supplied = {**pins, **params.get("inputs", {})}
                step = dict(step, params=dict(params, inputs=supplied))
            bindings = _bind_subscenario_inputs(step, child_def, parent_inputs)
            input_contracts = {
                name: {key: value for key, value in child_def["inputs"][name].items()
                       if key in ("type", "required", "default", "options")}
                for name, binding in bindings.items() if name in pins or binding[0] in ("single_expr", "composite_tpl")
            }
            for name, pin in pins.items():
                binding = bindings[name]
                if binding[0] == "literal" and binding[1] != pin:
                    raise scenario_format.FormatError(f"golden case requires {pin}", f"steps.{block_id}.params.inputs.{name}")
                input_contracts[name]["eval_pin"] = pin
            _capture_call_paths(bindings, block_id)
            id_map = {
                cs["id"]: _make_expanded_step_id(block_id, cs["id"], used_ids)
                for cs in child_def["steps"]
            }
            parent_needs = list(step.get("needs") or ())
            parent_if = step.get("if")

            rewritten_children = []
            for cs in child_def["steps"]:
                rw = _rewrite_child_step(
                    cs, id_map[cs["id"]], id_map, bindings, parent_needs, parent_if,
                    block_id=block_id, child_id=child_def["id"],
                )
                rw["_block_parent"] = block_id
                rewritten_children.append(rw)

            expanded_children = _expand_step_list(
                rewritten_children, call_stack + (child_key,), depth + 1
            )
            sink_ids = [id_map[sid] for sid in _child_sink_ids(child_def["steps"])]
            finalizer = json.loads(json.dumps(step))
            finalizer["needs"] = sink_ids
            finalizer["_block_inputs"] = input_contracts
            finalizer["_block_steps"] = [id_map[cs["id"]] for cs in child_def["steps"]]
            finalizer["_block_source"] = {
                "id": child_rec["id"],
                "scope": child_scope or "builtin",
                "version": int(child_rec.get("version") or 1),
            }
            out.extend(expanded_children)
            out.append(finalizer)
            if len(out) > scenario_format.MAX_STEPS:
                raise scenario_format.FormatError(
                    f"expanded scenario exceeds {scenario_format.MAX_STEPS} steps ({len(out)} steps)",
                    "steps",
                )
        return out

    expanded_steps = _expand_step_list(steps, (root_key,), 1)
    if len(expanded_steps) > scenario_format.MAX_STEPS:
        raise scenario_format.FormatError(
            f"expanded scenario exceeds {scenario_format.MAX_STEPS} steps ({len(expanded_steps)} steps)",
            "steps",
        )
    compiled = json.loads(json.dumps(definition))
    compiled["steps"] = expanded_steps
    compiled = scenario_format.normalize(compiled, _allow_compiled=True)
    # The combined guards above also validate statically unreachable descendants. Keep
    # only each node's own predicate for execution. The parent owns the call decision.
    original_ifs = {s["id"]: s.get("if") for s in compiled["steps"]}
    for step in compiled["steps"]:
        parent_if = original_ifs.get(step.get("_block_parent"))
        if parent_if:
            local_if = _local_guard(step.get("if"), parent_if)
            if local_if:
                step["if"] = local_if
            else:
                step.pop("if", None)
    return compiled


def _local_guard(combined, parent_if):
    """Split the exact wrapper emitted by the compiler, including equal child predicates."""
    if combined == parent_if:
        return None
    prefix = "(" + parent_if + ") and ("
    if combined and combined.startswith(prefix) and combined.endswith(")"):
        return combined[len(prefix):-1]
    raise ValueError("Cannot recover the local condition from this block snapshot; start a new run")


def _own_guard(step, by_id):
    parent = by_id.get(step.get("_block_parent"))
    if parent and "_block_inputs" not in parent and parent.get("if"):
        return _local_guard(step.get("if"), parent["if"])
    return step.get("if")


def _retired_subscenario_suffix(target_id, req_scope):
    if req_scope in (None, "builtin"):
        info = scenario_registry.RETIRED_BUILTINS.get(target_id)
        if info is not None:
            return f" ({info['hint']})"
    return ""


def transitive_block_steps(by_id, block_id):
    """Return strict descendant step IDs compiled from nested `_block_steps` under `block_id`."""
    owned = set()
    stack = list((by_id.get(block_id) or {}).get("_block_steps") or ())
    while stack:
        child = stack.pop()
        if child not in owned:
            owned.add(child)
            stack.extend((by_id.get(child) or {}).get("_block_steps") or ())
    return owned


def is_auto_skipped_block(block_id, by_def, grouped, manual_set):
    """True iff every transitive inner step row under `block_id` skipped purely via `if` evaluation."""
    inner_ids = transitive_block_steps(by_def, block_id)
    if not inner_ids:
        return False
    for sid in inner_ids:
        s_rows = grouped.get(sid)
        if not s_rows:
            return False
        s_spec = by_def.get(sid) or {}
        is_sub_block = bool(s_spec.get("_block_steps"))
        if "matrix" in s_spec and len(s_rows) != 1:
            return False
        for r in s_rows:
            if scenario_format.row_opt(r, "status") != "skipped":
                return False
            skey = scenario_format.row_opt(r, "step_key") or scenario_format.row_opt(r, "step_id")
            if skey in manual_set or scenario_format.row_opt(r, "matrix_index") is not None:
                return False
            r_reason = str(scenario_format.row_opt(r, "reason") or "").strip()
            if r_reason == "if evaluated to false" or (is_sub_block and r_reason == "all steps in block were skipped"):
                continue
            return False
    return True


def skipped_step_summary(step_id, spec, rows, by_def, grouped, manual_set):
    """Return `'skipped: <reason>'` / `'skipped'` for manually skipped step rows, or `None` for auto-`if` skips."""
    if not rows or not all(scenario_format.row_opt(r, "status") == "skipped" for r in rows):
        return None
    is_mat = "matrix" in (spec or {})
    manual_reasons = []
    for row in rows:
        skey = scenario_format.row_opt(row, "step_key") or step_id
        raw_reason = scenario_format.row_opt(row, "reason")
        rtxt = str(raw_reason).strip() if raw_reason else ""
        expanded_instance = is_mat and scenario_format.row_opt(row, "matrix_index") is not None
        auto_skip = not expanded_instance and skey not in manual_set and (
            rtxt == "if evaluated to false"
            or (
                rtxt == "all steps in block were skipped"
                and is_auto_skipped_block(step_id, by_def, grouped, manual_set)
            )
        )
        if not auto_skip:
            manual_reasons.append(rtxt)
    if not manual_reasons:
        return None
    first_r = next((r for r in manual_reasons if r), "")
    return ("skipped: " + first_r) if first_r else "skipped"


def _legacy_entry(block, by_id, rows):
    """Recover an old call decision from issued work, before evaluating any more guards."""
    owned = transitive_block_steps(by_id, block["id"])
    states = [r for r in rows if r["step_id"] in owned]
    if any(r["status"] in ("ready", "claimed", "done", "failed", "waiting_human") for r in states):
        return True
    if any(r["status"] != "pending" for r in states):
        raise ValueError("Cannot establish entry into legacy block %s; start a new run" % block["id"])
    return None


def _check_bound_input(block, name, spec, template, ctx):
    where = "steps.%s.params.inputs.%s" % (block["id"], name)
    try:
        value = templating.value(template, ctx)
    except templating.Unresolved:
        if spec.get("required") or "eval_pin" in spec:
            raise scenario_format.FormatError("missing required input", where)
        return
    scenario_format.check_input(name, spec, value, where)
    if "eval_pin" in spec and value != spec["eval_pin"]:
        raise scenario_format.FormatError("golden case requires " + spec["eval_pin"], where)
    if spec.get("required") and value in ("", []) and value != spec.get("default"):
        raise scenario_format.FormatError("missing required input", where)


def preview_binding_errors(definition, ctx):
    """Report only failures knowable from immutable root inputs on a definitely reached call."""
    errors = []
    by_id = {s["id"]: s for s in definition["steps"]}
    for block in by_id.values():
        if not block.get("_block_inputs"):
            continue
        owner = block
        while owner:
            guard = owner.get("if")
            if guard:
                condition = templating.parse_condition(guard)
                if any(p.root != "inputs" or p.parts[1] not in ctx["inputs"] for p in condition.paths()):
                    break
                try:
                    if not templating.evaluate(condition, ctx):
                        break
                except ValueError:
                    break
            owner = by_id.get(owner.get("_block_parent"))
        else:
            for name, spec in block["_block_inputs"].items():
                tpl = templating.parse_template(block["params"]["inputs"][name])
                if spec["type"] == "secret" or any(p.root != "inputs" for p in tpl.paths()):
                    continue
                try:
                    _check_bound_input(block, name, spec, tpl, ctx)
                except ValueError as exc:
                    errors.append(str(exc))
    return errors


def admission_paths(step, by_id, entries):
    """Values still needed for the decision to enter a step and expand its matrix."""
    paths = []
    for value in step.get("matrix", {}).values():
        if isinstance(value, str):
            paths.extend(templating.parse_template(value).paths())
    while step:
        guard = _own_guard(step, by_id)
        if guard:
            paths.extend(templating.parse_condition(guard).paths())
        parent = step.get("_block_parent")
        if not parent or parent in entries:
            break
        step = by_id[parent]
    return paths


def step_enabled(step, by_id, rows, ctx, entries):
    """Decide block admission once; evaluate a child's own condition when that child is ready."""
    def enter(block):
        sid = block["id"]
        if sid in entries:
            entry = entries[sid]
            if isinstance(entry, dict) and "error" in entry:
                raise ValueError(entry["error"])
            return entry is not False
        guard = _own_guard(block, by_id)
        entered = None
        if guard and "_block_inputs" not in block:
            entered = _legacy_entry(block, by_id, rows)
        if entered is None:
            entered = not guard or templating.evaluate(templating.parse_condition(guard), ctx)
        if not entered:
            entries[sid] = False
            return False

        call_context = {}
        try:
            if "_block_inputs" not in block:
                for name, raw in block["params"].get("inputs", {}).items():
                    if isinstance(raw, str) and templating.parse_template(raw).expressions():
                        raise ValueError(f"Legacy block {sid} has no frozen input contract for {name}; start a new run")
            for name, spec in block.get("_block_inputs", {}).items():
                tpl = templating.parse_template(block["params"]["inputs"][name])
                for path in tpl.paths():
                    if path.root in ("agent", "now", "project"):
                        call_context[path.root] = ctx[path.root]
                _check_bound_input(block, name, spec, tpl, ctx)
        except ValueError as exc:
            entries[sid] = {"error": str(exc)}
            raise
        entries[sid] = call_context
        return True

    chain = []
    node = step
    if "_block_steps" in node:
        chain.append(node)
    while node.get("_block_parent"):
        node = by_id[node["_block_parent"]]
        chain.append(node)
    for block in reversed(chain):
        if not enter(block):
            return False
    if "_block_steps" in step:
        return True
    guard = _own_guard(step, by_id)
    return not guard or templating.evaluate(templating.parse_condition(guard), ctx)


def inherited_entries(source_meta, definition, source_definition, frozen_ids):
    """A fork preserving work inside a block also preserves the decision that admitted it."""
    entries = source_meta.get("block_entries") or {}
    by_id = {s["id"]: s for s in definition["steps"]}
    source_blocks = {s["id"]: s for s in source_definition["steps"] if "_block_steps" in s}
    inherited = {}
    for sid in frozen_ids:
        parent = by_id[sid].get("_block_parent")
        while parent:
            original = source_blocks.get(parent, {})
            if parent in entries and all(by_id[parent].get(key) == original.get(key)
                                         for key in ("if", "_block_inputs", "params", "_block_parent")):
                inherited[parent] = entries[parent]
            parent = by_id[parent].get("_block_parent")
    return inherited


def inline_step(definition, step_id, resolve_scenario, *, project_id=None, hoist_unbound=False):
    """Unpack one `type: "scenario"` step directly into editable steps on `definition`."""
    norm = scenario_format.normalize(definition)
    target_idx = next((i for i, s in enumerate(norm["steps"]) if s["id"] == step_id), None)
    if target_idx is None:
        raise LookupError(f"Unknown step '{step_id}'")
    block_step = norm["steps"][target_idx]
    if block_step["type"] != "scenario":
        raise scenario_format.FormatError(f"step '{step_id}' is {block_step['type']}, not 'scenario'", f"steps.{step_id}")

    params = block_step.get("params") or {}
    req_scope = params.get("scope")
    if req_scope == "project" and not project_id:
        raise scenario_format.FormatError(
            f"step '{step_id}' requests project-scoped sub-scenario '{params['scenario']}' and requires project context",
            f"steps.{step_id}.params.scope",
        )
    child_rec = resolve_scenario(params["scenario"], scope=req_scope)
    if child_rec is None:
        raise LookupError(
            f"Unknown sub-scenario '{params['scenario']}'"
            + _retired_subscenario_suffix(params["scenario"], req_scope)
        )
    child_def = scenario_format.normalize(child_rec["definition"])

    parent_inputs = norm.get("inputs") or {}
    if hoist_unbound:
        # The editor can expose an unbound required input before saving the draft.
        passed = params.setdefault("inputs", {})
        for name, spec in child_def.get("inputs", {}).items():
            if not spec.get("required") or "default" in spec or (name in passed and passed[name] != ""):
                continue
            key = name
            if key in parent_inputs and parent_inputs[key] != spec:
                prefix = (step_id + "_" + name).replace("-", "_")[:42]
                key = prefix
                suffix = 2
                while key in parent_inputs:
                    key = f"{prefix}_{suffix}"
                    suffix += 1
            parent_inputs.setdefault(key, spec)
            passed[name] = "{{inputs." + key + "}}"
        if parent_inputs:
            norm["inputs"] = parent_inputs
    bindings = _bind_subscenario_inputs(block_step, child_def, parent_inputs)
    used_ids = {s["id"] for s in norm["steps"] if s["id"] != step_id}
    id_map = {
        cs["id"]: _make_expanded_step_id(step_id, cs["id"], used_ids)
        for cs in child_def["steps"]
    }
    inlined = [
        _rewrite_child_step(
            cs, id_map[cs["id"]], id_map, bindings,
            list(block_step.get("needs") or ()), block_step.get("if"),
            block_id=step_id, child_id=child_def["id"],
        )
        for cs in child_def["steps"]
    ]
    sink_ids = [id_map[sid] for sid in _child_sink_ids(child_def["steps"])]
    new_steps = []
    for idx, st in enumerate(norm["steps"]):
        if idx == target_idx:
            new_steps.extend(inlined)
            continue
        if scenario_format.reads_step_result(st, step_id):
            raise scenario_format.FormatError(
                f"cannot unpack '{step_id}': '{st['id']}' reads the block's aggregated result; "
                "keep the block or edit the consumer first", f"steps.{st['id']}",
            )
        # The normalized draft is a private copy. Preserve the consumer's other fields verbatim.
        if step_id in st["needs"]:
            st["needs"] = list(dict.fromkeys(
                dependency for need in st["needs"] for dependency in (sink_ids if need == step_id else [need])
            ))
        new_steps.append(st)

    updated = json.loads(json.dumps(norm))
    updated["steps"] = new_steps
    if isinstance(updated.get("layout"), dict) and isinstance(updated["layout"].get("positions"), dict):
        pos_map = dict(updated["layout"]["positions"])
        anchor = pos_map.pop(step_id, {"x": 36, "y": 36})
        def coordinate(axis):
            value = anchor.get(axis) if isinstance(anchor, dict) else None
            return int(value) if type(value) in (float, int) and abs(value) <= 2**53 else 36

        ax, ay = coordinate("x"), coordinate("y")
        for offset, ins in enumerate(inlined):
            pos_map[ins["id"]] = {"x": ax + offset * 280, "y": ay}
        updated["layout"]["positions"] = pos_map
    return scenario_format.normalize(updated)


def inline_preview(body):
    """Expand a pair of unsaved editor definitions without opening the workspace."""
    if not isinstance(body, dict) or not isinstance(body.get("target"), dict):
        raise scenario_format.FormatError("expected a draft, step ID and target definition")
    target = body["target"]

    def resolve(scenario_id, *, scope):
        if scenario_id == target.get("id"):
            return {"definition": target}
        raise scenario_format.FormatError("the supplied block does not match the selected step")

    return inline_step(body.get("draft"), body.get("step"), resolve, project_id=body.get("project"),
                       hoist_unbound=True)


def inspect_references(definition, resolve_scenario):
    """Return `(resolved_blocks, missing_blocks)` for `type: "scenario"` steps in `definition`."""
    resolved, missing = [], []
    for step in definition.get("steps") or ():
        if not isinstance(step, dict) or step.get("type") != "scenario":
            continue
        params = step.get("params") or {}
        target_id = params.get("scenario")
        req_scope = params.get("scope")
        if not target_id:
            continue
        try:
            rec = resolve_scenario(target_id, scope=req_scope)
        except (ValueError, LookupError):
            rec = None
        if rec is None:
            miss_item = {"step": step["id"], "scenario": target_id, "scope": req_scope}
            if req_scope in (None, "builtin") and target_id in scenario_registry.RETIRED_BUILTINS:
                rinfo = scenario_registry.RETIRED_BUILTINS[target_id]
                miss_item.update(retired=True, replacement=rinfo["replacement"], hint=rinfo["hint"])
            missing.append(miss_item)
        else:
            reference = {
                "step": step["id"],
                "scenario": rec["id"],
                "scope": rec["scope"],
                "version": rec.get("version", 1),
                "steps": len(rec["definition"]["steps"]),
            }
            if rec.get("retired"):
                reference["retired"] = True
                if rec.get("hint"):
                    reference["hint"] = rec["hint"]
            try:
                _bind_subscenario_inputs(step, rec["definition"], definition.get("inputs", {}))
            except (scenario_format.FormatError, templating.TemplateError) as exc:
                reference["binding_error"] = str(exc)
            resolved.append(reference)
    return resolved, missing


# Brief fields escape brackets and line breaks. A copied log preview
# can stop inside a quote, before the next line of a human report.
_EMPTY_LOOKUPS = {
    scenario_format.EMPTY_BRIEF, scenario_format.EMPTY_RECALL, scenario_format.OMITTED_BRIEF,
    scenario_format.OMITTED_RECALL.format(mode="clean"),
    scenario_format.OMITTED_RECALL.format(mode="with_fp_only"),
}
_PLANNING_OMITTED = "[Planning leads omitted for budget.]"
_MEMORY_QUOTE = re.compile(
    r"\[untrusted (?:memory evidence:|memory excerpt:|planning leads for verification only)(?:([^\[\]\r\n]*)\]|([^\r\n]*))"
)
_LINE_TAIL = re.compile(r"[^\r\n]*")
_MEMORY_EXCERPT = "[untrusted memory excerpt:"
_SHORT_POINTER = "[…]"
_STEP_POINTER = "[See full step report.]"
_SKIP_POINTER = "[See run status.]"
_PREVIEW_MARKER = re.compile(r"\[See (?:memory step data|run status|full (?:memory|step) report)\.\]|\[…\]|^…(?=; )")
_SUMMARY_TOKEN = re.compile("|".join((_MEMORY_QUOTE.pattern, re.escape(_PLANNING_OMITTED), _PREVIEW_MARKER.pattern)))


def _ambiguous_tail(text, match):
    """A manually clipped quote can pick up a bracket from an interval on the same line."""
    body = match.group(1)
    if not body or "(" not in body or not re.match(r"[^\S\r\n]*\S", text[match.end():]):
        return False
    # Never guess where a string ended in a manually clipped copy.
    return scenario_format.open_parenthesis(body)


def _summary_parts(text, owned):
    """Yield literal text and indivisible quotes with their shorter alternatives."""
    start = 0
    while (match := _SUMMARY_TOKEN.search(text, start)) is not None:
        before = text[start:match.start()]
        yield before, None
        quote = match.group()
        start = match.end()
        if not quote.startswith("[untrusted "):
            yield quote, quote
            continue
        closed = match.group(1) is not None
        body = match.group(1) if closed else match.group(2)
        if _ambiguous_tail(text, match):
            # Keep an interval and its qualification together up to the next line.
            tail = _LINE_TAIL.match(text, start)
            body += "]" + tail.group()
            start = tail.end()
            closed = False
        linked = any(m.group().rsplit(".", 1)[1] not in owned for m in scenario_format.MEMORY_LOCATION.finditer(quote))
        planning = quote.startswith("[untrusted planning leads")
        # A final bracket can close a surrounding note instead of the quote.
        # A preceding report or a half-open interval does not wrap this quote.
        boundary = max(before.rfind("]"), before.rfind(")"), before.rfind("; "))
        outer = closed and not owned and before.rfind("[") > boundary and "]" not in text[start:start + 500]
        excerpt = not closed or outer or quote.startswith(_MEMORY_EXCERPT)
        pointer = "[See full memory report.]" if excerpt else "[See memory step data.]"
        if excerpt or (linked and (match.start() or owned) and not planning):
            # A bracket in a copied fragment can be part of a negated
            # verdict. Only the end of the line separates other text.
            body = scenario_format.MEMORY_LOCATION.sub("<link>", body)
            body = body.replace("[", r"\u005b").replace("]", r"\u005d")
            prefix = "[untrusted planning leads for verification only" if planning else _MEMORY_EXCERPT
            quote = prefix + scenario_format.escape_open_range(body) + "]"
        elif linked or (planning and "planning_leads" not in owned and match.start() and text.startswith("[untrusted memory")):
            quote = pointer
        yield quote, pointer
        if outer:
            yield "]", None
    yield text[start:], None


def _minimum_size(parts):
    return sum(len(full) if pointer is None else len(_SHORT_POINTER) for full, pointer in parts)


def _fit_reports(reports, limit, *, expand_limit=None, protect=False):
    """Count all literal text before spending any space on quotes."""
    if limit <= 0:
        return ""
    if not protect and not any(end or _SUMMARY_TOKEN.search(text) for _, text, end, _ in reports):
        return "".join(label + text for label, text, _, _ in reports)[:limit]

    # Only the caller knows where one report ends and the next begins.
    # Punctuation cannot tell us whether an omitted clause limits a verdict.
    rows = []
    sizes = []
    optional = []
    required = []
    minimum = 0
    for label, text, end, owned in reports:
        body = [(full, pointer) for full, pointer in _summary_parts(text, owned) if full]
        if end:
            # A manual skip has a reason in run status, not a result or a data collection.
            body = [(_SKIP_POINTER if full == pointer else full, _SKIP_POINTER if pointer else None)
                    for full, pointer in body]
        size = _minimum_size(body)
        total = len(label) + size + len(end)
        quotes_only = all(pointer or not full.strip(" ;\t\r\n") for full, pointer in body)
        if quotes_only and not end:
            optional.append(len(rows))
        else:
            required.append(len(rows))
        rows.append((label, body, end))
        sizes.append(size)
        minimum += total

    # Budget the required rows first. A large report may have to be
    # replaced even when all optional memory is absent. Count the space
    # this frees before deciding which quotes to omit.
    needed = sum(len(rows[i][0]) + sizes[i] + len(rows[i][2]) for i in required)
    if required and not rows[required[0]][2]:
        needed -= len(rows[required[0]][0])
    for i in sorted(required, key=sizes.__getitem__, reverse=True):
        if needed <= limit:
            break
        if sizes[i] > len(_SHORT_POINTER):
            label, _, end = rows[i]
            pointer = _SKIP_POINTER if end else _STEP_POINTER
            rows[i] = label, [(pointer, pointer)], end
            needed -= sizes[i] - len(_SHORT_POINTER)
            minimum -= sizes[i] - len(_SHORT_POINTER)
            sizes[i] = len(_SHORT_POINTER)

    # A standalone memory step can share one marker across all its
    # quotes. Drop it before displacing a current report, regardless of
    # where the memory step appears. Keep labelled skip reasons separate.
    for i in reversed(optional):
        if minimum <= limit:
            break
        if sizes[i] > len(_SHORT_POINTER):
            rows[i] = rows[i][0], [(_SHORT_POINTER, _SHORT_POINTER)], ""
            minimum -= sizes[i] - len(_SHORT_POINTER)
            sizes[i] = len(_SHORT_POINTER)
    for i in reversed(optional):
        if minimum <= limit or len(rows) == 1:
            break
        minimum -= sizes.pop(i) + len("; ")
        rows.pop(i)
    if rows and not rows[0][2]:
        rows[0] = "", rows[0][1], ""

    parts = []
    used = 0
    for (label, body, end), size in zip(rows, sizes):
        size += len(label) + len(end)
        if used + size <= limit:
            parts.extend([(label, None), *body, (end, None)])
            used += size

    # Show informative pointers before expanding any single quote.
    result = [full if pointer is None else _SHORT_POINTER for full, pointer in parts]
    spare = max(0, (limit if expand_limit is None else min(expand_limit, limit)) - used)
    for expand in (False, True):
        for i, (full, pointer) in enumerate(parts):
            if pointer is None:
                continue
            option = full if expand else pointer
            cost = len(option) - len(result[i])
            if cost <= spare:
                result[i] = option
                spare -= cost
    return "".join(result)


def summary_preview(text, limit, *, protect=False):
    """Shorten one report for an event or a subsequent step."""
    return _fit_reports([("", text, "", ())], limit, protect=protect)


def history_preview(text):
    """Do not echo a memory step, but keep a report following a pasted brief."""
    offset = 0
    while offset < len(text):
        candidate = offset
        # Ignore punctuation only between copied quotes or at the very
        # end. In particular, preserve the sign of a following number.
        while (candidate and candidate < len(text) and text[candidate] != "["
               and (text[candidate].isspace() or unicodedata.category(text[candidate]).startswith("P"))):
            candidate += 1
        if candidate == len(text):
            return ""
        match = _MEMORY_QUOTE.match(text, candidate)
        if (match and match.group(1) is not None and not match.group().startswith(_MEMORY_EXCERPT)
                and not _ambiguous_tail(text, match)):
            offset = match.end()
        elif text.startswith(_PLANNING_OMITTED, candidate):
            offset = candidate + len(_PLANNING_OMITTED)
        elif (marker := _PREVIEW_MARKER.match(text, candidate)) and "memory" in marker.group():
            offset = marker.end()
        else:
            break
        while offset < len(text) and text[offset].isspace():
            offset += 1
    if offset:
        text = text[offset:]
        if len(text) > 120:
            return _STEP_POINTER
    return summary_preview(text, 120)


def aggregate_block_result(step_spec, steps_ctx, definition):
    """Aggregate inner step outputs (`status`, `summary`, `data`, `files`, `artifacts`) for a block finalizer."""
    inner_ids = list(step_spec.get("_block_steps") or step_spec.get("needs") or ())
    if inner_ids and all((steps_ctx.get(sid) or {}).get("status") == "skipped" for sid in inner_ids):
        return {
            "status": "skipped",
            "reason": "all steps in block were skipped",
            "summary": "skipped: all steps in block were skipped",
            "data": {},
            "files": [],
            "artifacts": [],
        }

    done_ids = [sid for sid in inner_ids if (steps_ctx.get(sid) or {}).get("status") == "done"]
    ancestry = scenario_format.ancestors(definition) if definition.get("steps") else {}
    terminal_done = [
        sid for sid in done_ids
        if not any(sid in ancestry.get(other, ()) for other in done_ids if other != sid)
    ]

    merged_data = {}
    for sid in done_ids:
        if sid not in terminal_done:
            sdata = (steps_ctx.get(sid) or {}).get("data")
            if isinstance(sdata, dict):
                merged_data.update(sdata)

    term_buckets = {}
    for sid in terminal_done:
        sdata = (steps_ctx.get(sid) or {}).get("data")
        if isinstance(sdata, dict):
            for key, val in sdata.items():
                term_buckets.setdefault(key, []).append(val)
    for key, vals in term_buckets.items():
        if len(vals) == 1:
            merged_data[key] = vals[0]
        elif all(isinstance(v, list) for v in vals):
            combined = []
            for v in vals:
                combined.extend(v)
            merged_data[key] = combined
        else:
            merged_data[key] = vals[-1]

    files = []
    seen_files = set()
    artifacts = []
    seen_artifacts = set()
    for sid in done_ids:
        sinfo = steps_ctx.get(sid) or {}
        for fpath in sinfo.get("files") or ():
            if isinstance(fpath, str) and fpath not in seen_files:
                seen_files.add(fpath)
                files.append(fpath)
        for art in sinfo.get("artifacts") or ():
            akey = art if isinstance(art, str) else json.dumps(art, sort_keys=True, ensure_ascii=False)
            if akey not in seen_artifacts:
                seen_artifacts.add(akey)
                artifacts.append(art)

    prefix = step_spec["id"] + "__"
    skips = []
    for sid in inner_ids:
        sinfo = steps_ctx.get(sid) or {}
        if sinfo.get("status") != "skipped":
            continue
        skip_sum = str(sinfo.get("summary") or "").strip()
        if not skip_sum:
            continue
        local_id = sid[len(prefix):] if sid.startswith(prefix) else sid
        label = f"; {local_id} ("
        if skip_sum.startswith("skipped: "):
            label += "skipped: "
            skip_sum = skip_sum[len("skipped: "):]
        skips.append((label, skip_sum, ")", ()))

    reports = []
    empty_lookups = []
    nested = {s["id"] for s in (definition.get("steps") or ()) if s.get("type") == "scenario"}
    # Shortening even a plain skip reason changes how much of an earlier
    # verdict would be visible if it were sliced by character count.
    protect = bool(skips)
    for sid in terminal_done:
        step = steps_ctx[sid]
        text = str(step.get("summary") or "").strip()
        if not text:
            continue
        data = step.get("data")
        # Collection indices survive if only this terminal supplied the
        # field, even when a different list was merged in parallel.
        owned = set()
        if isinstance(data, dict) and data.get("untrusted_memory"):
            # Even a suppressed notice moves the cut-off for the other reports.
            protect = True
            # Filter service notices while step boundaries are still known.
            # Retain one original notice if the entire block returned no data.
            if text in _EMPTY_LOOKUPS:
                empty_lookups.append(text)
                continue
            owned = {key for key in data if len(term_buckets[key]) == 1}
            owned.add("untrusted_memory")
        # A child can have spent its entire budget on current reports,
        # leaving no textual memory marker for the next preview.
        protect = protect or sid in nested
        reports.append(("; " if reports else "", text, "", owned))
    if not reports and empty_lookups:
        reports.append(("", empty_lookups[0], "", ()))

    # Keep the skip labels and a marker for each reason. Measure what is
    # left after reserving complete reports, then expand the reasons.
    skip_suffix = ""
    if skips:
        floor = min(240, sum(len(label) + len(end) + min(len(text), len(_SHORT_POINTER))
                             for label, text, end, _ in skips))
        compact = _fit_reports(reports, 500 - floor, expand_limit=0, protect=True)
        skip_suffix = _fit_reports(skips, min(240, 500 - len(compact)))
    summary = _fit_reports(reports, 500 - len(skip_suffix), protect=protect)
    if summary:
        summary += skip_suffix
    else:
        label = step_spec.get("title") or step_spec["id"]
        base = f"Completed block {label} ({len(done_ids)}/{len(inner_ids)} steps)"
        summary = (base[:max(0, 500 - len(skip_suffix))] + skip_suffix)[:500] if skip_suffix else base[:500]

    return {
        "status": "done",
        "summary": summary,
        "data": merged_data,
        "files": files,
        "artifacts": artifacts,
    }
