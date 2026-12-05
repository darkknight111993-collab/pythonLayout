import argparse
import json
import os
import re
import xml.etree.ElementTree as ET
from xml.dom import minidom
import tree_sitter_c as tsc
from tree_sitter import Language, Parser

# ==============================================================================
# CONFIGURATION: Adjust these mappings to match your decompiled C patterns
# ==============================================================================

# Map constructor function names to UI component types
CONSTRUCTOR_MAP = {
    "CreateButton": "Button",
    "CreateTextBox": "TextBox",
    "CreateLabel": "Label",
    "CreateImage": "Image",
    "sub_405100": "ItemSlot",  # Example custom component constructor
}

# Map C++ VTable symbols to custom component types
VTABLE_MAP = {
    "off_502100": "ItemSlot",
    "off_502200": "HealthBar",
}

# Map raw struct memory offsets to standard properties
OFFSET_MAP = {
    16: "x",
    20: "y",
    24: "w",
    28: "h",
    32: "control_id",
}

# Map setter functions to XML sections (asset, event, parent, prop)
SETTER_MAP = {
    "SetSprite": ("asset", "path"),
    "SetTexture": ("asset", "path"),
    "SetOnClick": ("event", "on_click"),
    "SetOnEnter": ("event", "on_enter"),
    "SetParent": ("parent", None),
    "SetHotkey": ("prop", "hotkey"),
    "SetVisible": ("prop", "visible"),
}

# Map dialog-opening functions to the argument index holding the dialog function/ID
DIALOG_OPENERS = {
    "ShowDialog": 0,       # e.g., ShowDialog(sub_409500)
    "OpenPopup": 0,        # e.g., OpenPopup(CreateSettingsDialog)
    "CreateDialogBox": 1,  # e.g., CreateDialogBox(parent, sub_409500)
}

# IDA Hex-Rays UI param-struct initializers -> component type
IDA_PARAM_CTORS = {
    "sub_416D42": "Button",
    "sub_424C3F": "Edit",
    "sub_425E00": "Image",
}

# IDA setter functions
IDA_POS_SETTER = "sub_A213E0"       # sub_A213E0(ctrl, x, y)
IDA_VISIBLE_SETTER = "sub_A7195B"   # sub_A7195B(ctrl, visible)
IDA_ENABLE_SETTER = "sub_A7128D"    # sub_A7128D(ctrl, enabled)
IDA_SPRITE_SETTER = "sub_A70CA0"    # sub_A70CA0(ctrl, sprite)
IDA_HOTKEY_SETTER = "sub_A7A1A0"    # sub_A7A1A0(ctrl, key)
IDA_RENDER_TEX = "sub_A26F80"       # sub_A26F80(ctx, x, y, tex, ...)
IDA_MODAL_RUN = "sub_A707F2"        # sub_A707F2(dlg, ...)


def _index_functions(source_bytes: bytes) -> dict[str, int]:
    """Single-pass index of function definitions -> byte start offset."""
    index: dict[str, int] = {}
    for m in re.finditer(rb"(?m)^[^\n;]*\b(sub_[0-9A-Fa-f]+|[a-zA-Z_]\w*)\s*\([^;]*\)\s*\r?\n\s*\{", source_bytes):
        index.setdefault(m.group(1).decode("ascii", errors="ignore"), m.start())
    return index


def extract_function_slice(
    source_bytes: bytes, func_name: str, func_index: dict[str, int] | None = None
) -> bytes | None:
    """Fast-extract a single C function definition from a large file by brace matching."""
    if func_index is not None:
        start = func_index.get(func_name)
        if start is None:
            return None
        brace_start = source_bytes.find(b"{", start)
    else:
        pattern = re.compile(
            rf"(?m)^[^\n;]*\b{re.escape(func_name)}\s*\([^;]*\)\s*\r?\n\s*\{{".encode("utf-8")
        )
        m = pattern.search(source_bytes)
        if not m:
            return None
        start = m.start()
        brace_start = source_bytes.find(b"{", m.end() - 1)
    if brace_start == -1:
        return None
    depth = 0
    in_str = False
    in_char = False
    escape = False
    i = brace_start
    n = len(source_bytes)
    while i < n:
        b = source_bytes[i]
        if escape:
            escape = False
        elif b == 92:  # '\\'
            escape = True
        elif in_str:
            if b == 34:  # '"'
                in_str = False
        elif in_char:
            if b == 39:  # "'"
                in_char = False
        else:
            if b == 34:
                in_str = True
            elif b == 39:
                in_char = True
            elif b == 123:  # '{'
                depth += 1
            elif b == 125:  # '}'
                depth -= 1
                if depth == 0:
                    return source_bytes[start : i + 1]
        i += 1
    return None


class UIComponent:
    """Represents an extracted UI component and its metadata."""

    def __init__(self, var_name: str, comp_type: str = "Unknown"):
        self.var_name = var_name
        self.comp_type = comp_type
        self.vtable = None
        self.parent_var = None
        self.attrs = {"x": "0", "y": "0", "w": "0", "h": "0"}
        self.assets = {}
        self.events = {}
        self.props = {}
        self.children = []


def get_node_text(node, source_bytes: bytes) -> str:
    """Extract raw UTF-8 text from a tree-sitter AST node."""
    return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="ignore").strip()


def clean_literal(text: str) -> str:
    """Remove surrounding quotes or address-of operators from literals."""
    return text.strip().strip('"').strip("'").lstrip("&")


def find_function_node(root_node, func_name: str, source_bytes: bytes):
    """Locate the AST node of the target C function definition."""
    stack = [root_node]
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            declarator = node.child_by_field_name("declarator")
            if declarator and func_name in get_node_text(declarator, source_bytes):
                return node
        stack.extend(reversed(node.children))
    return None


def parse_call_args(call_node, source_bytes: bytes) -> list[str]:
    """Extract a list of argument strings from a C function call expression."""
    args_node = call_node.child_by_field_name("arguments")
    if not args_node:
        return []
    args = []
    for child in args_node.children:
        if child.type not in ("(", ")", ","):
            args.append(get_node_text(child, source_bytes))
    return args


def _normalize_this_expr(expr: str, aliases: dict[str, str]) -> str | None:
    """Normalize IDA 'this + N', '*(this + N)', 'this[idx]', or alias vars to 'this+N'."""
    expr = expr.strip()
    # Resolve local variable alias (e.g. v5 -> this+4116)
    m_var = re.match(r"^(?:&\s*)?([a-zA-Z_]\w*)$", expr)
    if m_var and m_var.group(1) in aliases:
        return aliases[m_var.group(1)]
    # (_DWORD *)(v5 + 68) -> strip +68 (CControl base subobject offset)
    m_sub = re.search(r"\(\s*([a-zA-Z_]\w*)\s*\+\s*68\s*\)", expr)
    if m_sub and m_sub.group(1) in aliases:
        return aliases[m_sub.group(1)]
    # this + 5036 (where 4968 + 68 = 5036, 4256 + 68 = 4324) -> keep raw or map
    m_off = re.search(r"\bthis\s*\+\s*(\d+|0x[0-9A-Fa-f]+)\b", expr)
    if m_off:
        return f"this+{int(m_off.group(1), 0)}"
    m_idx = re.search(r"\bthis\[(\d+)\]", expr)
    if m_idx:
        return f"this+{int(m_idx.group(1)) * 4}"
    return None


def _clean_ida_str_sym(sym: str) -> str:
    """Convert IDA string symbol like aLoBt1p_0 or aOneclick1pButt to readable name."""
    s = clean_literal(sym)
    if s.startswith("a") and len(s) > 1 and s[1].isupper():
        s = re.sub(r"_\d+$", "", s[1:])
    return s


def extract_ida_patterns(
    func_text: str,
    components: dict[str, UIComponent],
    aliases: dict[str, str],
):
    """Extract IDA Hex-Rays UI controls, layouts, renders, and setters from a function."""

    def get_or_create(var_name: str, comp_type: str = "Unknown") -> UIComponent:
        if var_name not in components:
            components[var_name] = UIComponent(var_name, comp_type)
        elif comp_type != "Unknown" and components[var_name].comp_type == "Unknown":
            components[var_name].comp_type = comp_type
        return components[var_name]

    # Map subobject offsets (+68) to primary control offset if already created
    def resolve_ctrl(expr: str) -> str | None:
        key = _normalize_this_expr(expr, aliases)
        if not key:
            return None
        if key.startswith("this+"):
            off = int(key.split("+")[1])
            if f"this+{off - 68}" in components:
                return f"this+{off - 68}"
        return key

    # Per-struct param states keyed by base var (e.g. "v53", "v42", "v38")
    struct_states: dict[str, dict] = {}
    var_to_struct_field: dict[str, tuple[str, str]] = {}
    last_sprite: str | None = None
    last_text: str | None = None
    last_btn_comp: UIComponent | None = None
    last_if_ctrl: str | None = None

    def _new_state(ctype: str) -> dict:
        return {
            "type": ctype,
            "x": "0",
            "y": "0",
            "w": "auto",
            "h": "auto",
            "control_id": None,
            "sprite": None,
            "text": None,
            "max_len": None,
            "password": False,
        }

    for raw_line in func_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Track local aliases: v5 = *(_DWORD *)(this + 4116); or v3 = this[2016];
        m_alias = re.match(
            r"^([a-zA-Z_]\w*)\s*=\s*(?:\([^)]+\)\s*)*(\*?)\s*\(?\s*this\s*\+\s*(\d+|0x[0-9A-Fa-f]+)\s*\)?;",
            line,
        )
        if m_alias:
            aliases[m_alias.group(1)] = f"this+{int(m_alias.group(3), 0)}"
            continue
        m_alias_idx = re.match(r"^([a-zA-Z_]\w*)\s*=\s*this\[(\d+)\];", line)
        if m_alias_idx:
            aliases[m_alias_idx.group(1)] = f"this+{int(m_alias_idx.group(2)) * 4}"
            continue

        # Track texture loads in Init: *(_DWORD *)(this + 544) = sub_A28C50(..., aLoLogtable00, ...);
        if "sub_A28C50" in line:
            m_tex = re.match(r"^\*\(_DWORD \*\)\(this \+ (\d+)\) = sub_A28C50", line)
            if m_tex and last_sprite:
                comp = get_or_create(f"this+{m_tex.group(1)}", "Image")
                comp.assets["sprite"] = last_sprite
                last_sprite = None

        # Track if ( *(_DWORD *)(this + 4116) ) guard for 2-arg sub_A213E0(x, y)
        m_if = re.match(r"^if\s*\(\s*\*\(_DWORD \*\)\((this \+ \d+)\)\s*\)$", line)
        if m_if:
            last_if_ctrl = resolve_ctrl(m_if.group(1))
            continue

        # Reset Edit password flag on sub_424A3A(v42)
        m_rst = re.search(r"sub_424A3A\(\s*(v\d+)\s*\)", line)
        if m_rst and m_rst.group(1) in struct_states:
            struct_states[m_rst.group(1)]["password"] = False

        # Track param-struct init: sub_416D42(v53) / sub_424C3F(v42) / sub_425E00(v38)
        for ctor, ctype in IDA_PARAM_CTORS.items():
            m_ctor = re.search(rf"\b{ctor}\(\s*v(\d+)\s*\)", line)
            if m_ctor:
                base_num = int(m_ctor.group(1))
                base_var = f"v{base_num}"
                struct_states[base_var] = _new_state(ctype)
                if ctype == "Button":
                    offsets = {2: "x", 3: "y", 4: "w", 5: "h", 8: "control_id"}
                elif ctype == "Edit":
                    offsets = {1: "x", 2: "y", 3: "w", 4: "h", 7: "control_id", 10: "max_len"}
                else:
                    offsets = {}
                for delta, field in offsets.items():
                    var_to_struct_field[f"v{base_num + delta}"] = (base_var, field)
                if ctype == "Image":
                    # v39[9..11], v41 (or v49[9..11], v51)
                    arr_var = f"v{base_num + 1}"
                    var_to_struct_field[f"{arr_var}[9]"] = (base_var, "x")
                    var_to_struct_field[f"{arr_var}[10]"] = (base_var, "y")
                    var_to_struct_field[f"{arr_var}[11]"] = (base_var, "w")
                    var_to_struct_field[f"{arr_var}[12]"] = (base_var, "h")
                    var_to_struct_field[f"v{base_num + 3}"] = (base_var, "control_id")
                break

        # Track sprite lookup: sub_6A327C((void *)this, ..., aLoBt1p_0)
        m_spr = re.search(r"sub_6A327C\([^,]+,\s*[^,]+,\s*([a-zA-Z_]\w*)", line)
        if m_spr:
            last_sprite = _clean_ida_str_sym(m_spr.group(1))

        # Track label/text: sub_9DB6D0(aSinglemode) or sub_4015E9(..., aOneclick1pButt)
        m_txt = re.search(r"(?:sub_9DB6D0|sub_4015E9)\((?:[^,]+,\s*)?(?:\([^)]+\)\s*)?([a-zA-Z_]\w*)\)", line)
        if m_txt and m_txt.group(1).startswith("a"):
            last_text = _clean_ida_str_sym(m_txt.group(1))

        # Track param-struct fields
        m_assign = re.match(r"^([a-zA-Z_]\w*(?:\[\d+\])?)\s*([|^]?=)\s*(.+);$", line)
        if m_assign:
            lhs, op, rhs = m_assign.groups()
            rhs = rhs.strip()
            if op == "^=" and rhs in ("0x700u", "0x700"):
                for st in struct_states.values():
                    if st["type"] == "Edit":
                        st["password"] = True
            elif op == "=" and lhs in var_to_struct_field:
                base_var, field = var_to_struct_field[lhs]
                val = "auto" if rhs == "0x10000000" else rhs
                struct_states[base_var][field] = val

        # Match control init call: (*(_DWORD *)(this + 4968) + 140)(this + 4968, v53)
        # or (**(_DWORD **)(this + 4116) + 144)(*(_DWORD *)(this + 4116), v42)
        m_init = re.search(
            r"\+\s*(140|144)\)\)\(\s*(?:\*\([^)]+\)\s*)?\(?(this\s*\+\s*\d+)\)?\s*,\s*(v\d+)\s*\)",
            line,
        )
        if m_init:
            ctrl_key = resolve_ctrl(m_init.group(2))
            base_var = m_init.group(3)
            st = struct_states.get(base_var)
            if ctrl_key and st:
                comp = get_or_create(ctrl_key, st["type"])
                comp.attrs["x"] = st["x"]
                comp.attrs["y"] = st["y"]
                comp.attrs["w"] = st["w"]
                comp.attrs["h"] = st["h"]
                if st["control_id"]:
                    comp.attrs["control_id"] = st["control_id"]
                if last_sprite:
                    comp.assets["sprite"] = last_sprite
                    last_sprite = None
                if last_text:
                    comp.props["text"] = last_text
                    last_text = None
                if st["max_len"]:
                    comp.props["max_len"] = st["max_len"]
                if st["password"]:
                    comp.props["password"] = "true"

        # Match sub_A7BEF1((void *)(this + 8508), this, 6006, ...) or sub_A7BEF1(this, 6006, x, y, ...)
        m_btn = re.search(
            r"sub_A7BEF1\(\s*(?:\(void \*\)\((this \+ \d+)\)\s*,\s*[^,]+|this)\s*,\s*(\d+)\s*,\s*([^,]+)\s*,\s*([^,]+)",
            line,
        )
        if m_btn:
            btn_id = m_btn.group(2)
            ctrl_key = resolve_ctrl(m_btn.group(1)) if m_btn.group(1) else f"btn_{btn_id}"
            if ctrl_key:
                comp = get_or_create(ctrl_key, "Button")
                comp.attrs["control_id"] = btn_id
                comp.attrs["x"] = m_btn.group(3).strip()
                comp.attrs["y"] = m_btn.group(4).strip()
                if last_text:
                    comp.props["text"] = last_text
                    last_text = None
                last_btn_comp = comp

        # Match sub_A70D5F(this + 8508) right after sub_A7BEF1 to recover exact struct offset
        m_post = re.search(r"sub_A70D5F\(\s*(this \+ \d+)\s*\)", line)
        if m_post and last_btn_comp is not None:
            new_key = resolve_ctrl(m_post.group(1))
            if new_key and last_btn_comp.var_name.startswith("btn_"):
                old_key = last_btn_comp.var_name
                components.pop(old_key, None)
                last_btn_comp.var_name = new_key
                components[new_key] = last_btn_comp
            last_btn_comp = None

        # Match sub_A7BFDD((int)(this + off)) / sub_8E1818(this + off) in dialog ctors
        m_dlg_btn = re.search(r"sub_A7BFDD\(\s*(?:\(int\)\s*)?\((this \+ \d+)\)\s*\)", line)
        if m_dlg_btn:
            get_or_create(resolve_ctrl(m_dlg_btn.group(1)) or m_dlg_btn.group(1), "Button")
        m_dlg_edit = re.search(r"sub_8E1818\(\s*(this \+ \d+)\s*\)", line)
        if m_dlg_edit:
            get_or_create(resolve_ctrl(m_dlg_edit.group(1)) or m_dlg_edit.group(1), "Edit")

        # Match sub_A705CC((int)this, ...) -> Dialog root sprite/title
        if "sub_A705CC" in line:
            comp = get_or_create("this", "Dialog")
            if last_sprite:
                comp.assets["sprite"] = last_sprite
            if last_text:
                comp.props["title"] = last_text

        # Match sub_A213E0(ctrl, x, y) or 2-arg sub_A213E0(x, y) under if (*(_DWORD *)(this + N))
        m_pos3 = re.search(r"sub_A213E0\((.+),\s*(\d+),\s*(\d+)\)", line)
        m_pos2 = re.search(r"sub_A213E0\(\s*(\d+)\s*,\s*(\d+)\s*\)", line)
        if m_pos3:
            ctrl_key = resolve_ctrl(m_pos3.group(1))
            if ctrl_key:
                comp = get_or_create(ctrl_key)
                nx, ny = m_pos3.group(2), m_pos3.group(3)
                if comp.attrs["x"] == "0" and comp.attrs["y"] == "0":
                    comp.attrs["x"], comp.attrs["y"] = nx, ny
                elif (comp.attrs["x"], comp.attrs["y"]) != (nx, ny):
                    comp.props["alt_pos"] = f"{nx},{ny}"
        elif m_pos2 and last_if_ctrl:
            comp = get_or_create(last_if_ctrl)
            nx, ny = m_pos2.group(1), m_pos2.group(2)
            if comp.attrs["x"] == "0" and comp.attrs["y"] == "0":
                comp.attrs["x"], comp.attrs["y"] = nx, ny
            elif (comp.attrs["x"], comp.attrs["y"]) != (nx, ny):
                comp.props["alt_pos"] = f"{nx},{ny}"
            last_if_ctrl = None
        else:
            last_if_ctrl = None

        # Match sub_A7A1A0(ctrl, key) -> SetHotkey
        m_hk = re.search(r"sub_A7A1A0\((.+),\s*(\d+)\)", line)
        if m_hk:
            ctrl_key = resolve_ctrl(m_hk.group(1))
            if ctrl_key:
                get_or_create(ctrl_key).props["hotkey"] = m_hk.group(2)

        # Match sub_A26F80(ctx, x, y, tex_var, ...) -> OnRender direct draw
        m_ren = re.search(r"sub_A26F80\([^,]+,\s*(\d+),\s*(\d+),\s*([a-zA-Z_]\w*)", line)
        if m_ren:
            ctrl_key = resolve_ctrl(m_ren.group(3))
            if ctrl_key:
                comp = get_or_create(ctrl_key, "Image")
                comp.attrs["x"] = m_ren.group(1)
                comp.attrs["y"] = m_ren.group(2)
                comp.props["render_direct"] = "true"


def extract_components(func_node, source_bytes: bytes) -> dict[str, UIComponent]:
    """Traverse the function body to extract components, properties, and events."""
    components: dict[str, UIComponent] = {}

    def get_or_create(var_name: str) -> UIComponent:
        if var_name not in components:
            components[var_name] = UIComponent(var_name)
        return components[var_name]

    stack = [func_node]
    while stack:
        node = stack.pop()

        # 1. Handle assignments: constructor calls, vtables, offsets, or callbacks
        if node.type == "assignment_expression":
            left_node = node.child_by_field_name("left")
            right_node = node.child_by_field_name("right")
            if left_node and right_node:
                left_text = get_node_text(left_node, source_bytes)
                right_text = get_node_text(right_node, source_bytes)

                # Case A: Constructor assignment -> v1 = CreateButton(id, x, y, w, h)
                if right_node.type == "call_expression":
                    callee_node = right_node.child_by_field_name("function")
                    if callee_node:
                        callee = get_node_text(callee_node, source_bytes)
                        if callee in CONSTRUCTOR_MAP:
                            comp = get_or_create(left_text)
                            comp.comp_type = CONSTRUCTOR_MAP[callee]
                            args = parse_call_args(right_node, source_bytes)
                            if len(args) >= 5:
                                comp.attrs["control_id"] = clean_literal(args[0])
                                comp.attrs["x"] = clean_literal(args[1])
                                comp.attrs["y"] = clean_literal(args[2])
                                comp.attrs["w"] = clean_literal(args[3])
                                comp.attrs["h"] = clean_literal(args[4])

                # Case B: VTable assignment -> *(_DWORD *)v1 = &off_502100
                vtable_match = re.search(r"\b(off_[0-9A-Fa-f]+)\b", right_text)
                if vtable_match:
                    var_match = re.search(r"\b(v\d+|[a-zA-Z_]\w*)\b\s*$", left_text)
                    if var_match:
                        vtable_sym = vtable_match.group(1)
                        comp = get_or_create(var_match.group(1))
                        comp.vtable = vtable_sym
                        comp.comp_type = VTABLE_MAP.get(vtable_sym, f"Unknown_{vtable_sym}")

                # Case C: Raw offset assignment -> *(DWORD *)(v1 + 16) = 350
                offset_match = re.search(r"\(\s*([a-zA-Z_]\w*)\s*\+\s*(\d+|0x[0-9A-Fa-f]+)\s*\)", left_text)
                if offset_match:
                    var_name = offset_match.group(1)
                    offset_val = int(offset_match.group(2), 0)
                    comp = get_or_create(var_name)
                    if offset_val in OFFSET_MAP:
                        comp.attrs[OFFSET_MAP[offset_val]] = clean_literal(right_text)
                    else:
                        comp.props[f"offset_{offset_val}"] = clean_literal(right_text)

                # Case D: Struct field event assignment -> v1->onClick = sub_402100
                field_match = re.match(r"^([a-zA-Z_]\w*)->([a-zA-Z_]\w*)$", left_text)
                if field_match:
                    var_name, field_name = field_match.groups()
                    comp = get_or_create(var_name)
                    if "click" in field_name.lower() or "on" in field_name.lower():
                        comp.events[field_name] = clean_literal(right_text)
                    else:
                        comp.props[field_name] = clean_literal(right_text)

        # 2. Handle standalone setter calls: SetSprite(v1, "btn.png"), SetParent(v1, v0)
        elif node.type == "call_expression":
            callee_node = node.child_by_field_name("function")
            if callee_node:
                callee = get_node_text(callee_node, source_bytes)
                if callee in SETTER_MAP:
                    args = parse_call_args(node, source_bytes)
                    if len(args) >= 2:
                        target_var = args[0]
                        val = clean_literal(args[1])
                        comp = get_or_create(target_var)
                        kind, key = SETTER_MAP[callee]
                        if kind == "asset":
                            comp.assets[key] = val
                        elif kind == "event":
                            comp.events[key] = val
                        elif kind == "parent":
                            comp.parent_var = val
                        elif kind == "prop":
                            comp.props[key] = val

        stack.extend(reversed(node.children))

    extract_ida_patterns(get_node_text(func_node, source_bytes), components, {})
    return components


def find_dialogs_recursive(
    root_node,
    start_func: str,
    source_bytes: bytes,
    max_depth: int = 2,
    visited_funcs: set[str] | None = None,
) -> dict[str, dict]:
    """Recursively trace event handlers to discover dynamically opened dialogs."""
    if visited_funcs is None:
        visited_funcs = set()

    discovered_dialogs: dict[str, dict] = {}

    def dfs(func_name: str, depth: int, trigger_func: str):
        # Guard against infinite loops and excessive call-graph depth
        if depth > max_depth or func_name in visited_funcs:
            return
        visited_funcs.add(func_name)

        func_node = find_function_node(root_node, func_name, source_bytes)
        if not func_node:
            return

        dlg_ctors: dict[str, str] = {}
        last_dlg_ctor: str | None = None
        stack = [func_node]
        while stack:
            node = stack.pop()
            if node.type == "call_expression":
                callee_node = node.child_by_field_name("function")
                if callee_node:
                    callee = get_node_text(callee_node, source_bytes)
                    args = parse_call_args(node, source_bytes)

                    # Track IDA dialog constructor calls like sub_63FDE2(v4, this)
                    if callee.startswith("sub_") and callee != IDA_MODAL_RUN and args:
                        dlg_ctors[clean_literal(args[0])] = callee
                        last_dlg_ctor = callee

                    # Case 1: Found a known dialog opener
                    if callee in DIALOG_OPENERS:
                        arg_idx = DIALOG_OPENERS[callee]
                        if len(args) > arg_idx:
                            dlg_func = clean_literal(args[arg_idx])
                            if dlg_func not in discovered_dialogs:
                                dlg_node = find_function_node(root_node, dlg_func, source_bytes)
                                dlg_comps = (
                                    extract_components(dlg_node, source_bytes)
                                    if dlg_node
                                    else {}
                                )
                                discovered_dialogs[dlg_func] = {
                                    "trigger_func": trigger_func,
                                    "components": dlg_comps,
                                }
                    # Case 1b: IDA modal runner sub_A707F2(v4, ...) or sub_A707F2(0, 1, 1)
                    elif callee == IDA_MODAL_RUN and args:
                        dlg_var = clean_literal(args[0])
                        dlg_func = dlg_ctors.get(dlg_var) if len(args) >= 4 else last_dlg_ctor
                        if dlg_func and dlg_func not in discovered_dialogs:
                            dlg_node = find_function_node(root_node, dlg_func, source_bytes)
                            dlg_comps = (
                                extract_components(dlg_node, source_bytes)
                                if dlg_node
                                else {}
                            )
                            discovered_dialogs[dlg_func] = {
                                "trigger_func": trigger_func,
                                "components": dlg_comps,
                            }
                    # Case 2: Trace deeper into sub-functions
                    elif depth < max_depth and callee.startswith("sub_"):
                        dfs(callee, depth + 1, trigger_func)

            stack.extend(reversed(node.children))

    dfs(start_func, 0, start_func)
    return discovered_dialogs


def serialize_components_tree(
    container_el: ET.Element,
    components: dict[str, UIComponent],
    trigger_to_dialog: dict[str, str] | None = None,
):
    """Build parent-child hierarchy and serialize components into XML elements."""
    if trigger_to_dialog is None:
        trigger_to_dialog = {}

    # Reset children lists before linking to avoid duplicates
    for comp in components.values():
        comp.children = []

    roots = []
    for comp in components.values():
        if comp.parent_var and comp.parent_var in components:
            components[comp.parent_var].children.append(comp)
        else:
            roots.append(comp)

    def serialize_node(parent_el: ET.Element, comp: UIComponent):
        attrib = {"type": comp.comp_type, "id": comp.var_name}
        m_off = re.match(r"^this\+(\d+)$", comp.var_name)
        if m_off:
            off_int = int(m_off.group(1))
            attrib["offset"] = f"0x{off_int:X}"
        if comp.vtable:
            attrib["vtable"] = comp.vtable
        attrib.update(comp.attrs)

        comp_el = ET.SubElement(parent_el, "Component", **attrib)

        if comp.assets:
            ET.SubElement(comp_el, "Asset", **comp.assets)

        if comp.props:
            props_el = ET.SubElement(comp_el, "Properties")
            for k, v in comp.props.items():
                ET.SubElement(props_el, "Prop", name=k, value=v)

        if comp.events:
            events_el = ET.SubElement(comp_el, "Events")
            for ev_name, target_fn in comp.events.items():
                ev_attrib = {"name": ev_name, "target_func": target_fn}
                if target_fn in trigger_to_dialog:
                    ev_attrib["opens_dialog"] = trigger_to_dialog[target_fn]
                ET.SubElement(events_el, "Event", **ev_attrib)

        if comp.children:
            children_el = ET.SubElement(comp_el, "Children")
            for child in comp.children:
                serialize_node(children_el, child)

    for root_comp in roots:
        serialize_node(container_el, root_comp)


def _load_ui_dump_index(ui_dump_path: str | None) -> dict[str, dict]:
    """Load ui_dump_all.json indexed by lowercase class name and vtable/init_funcs."""
    if not ui_dump_path or not os.path.exists(ui_dump_path):
        return {}
    with open(ui_dump_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    by_name: dict[str, dict] = {}
    for entry in data.get("classes", []):
        cname = entry.get("class", "")
        if cname:
            by_name[cname.lower()] = entry
    return by_name


def _resolve_dialog_from_ui_dump(
    dlg_comps: dict[str, UIComponent], ui_dump_index: dict[str, dict]
) -> dict | None:
    """Match a dialog's title/class/sprite against ui_dump_all.json."""
    if not ui_dump_index:
        return None
    root = dlg_comps.get("this")
    candidates = []
    if root:
        title = root.props.get("title", "")
        if title:
            candidates.append(title.lower())
            # e.g. FindpasswordDi -> CFindPasswordDlg
            stem = re.sub(r"di(a(l(o(g)?)?)?)?$", "", title.lower())
            if stem:
                candidates.append(f"c{stem}dlg")
    for cand in candidates:
        if cand in ui_dump_index:
            return ui_dump_index[cand]
    for cand in candidates:
        for k, entry in ui_dump_index.items():
            if cand and (cand in k or k in cand):
                return entry
    return None


def _merge_ui_dump_components(entry: dict, comps: dict[str, UIComponent]):
    """Merge components from a ui_dump_all.json class entry into UIComponent map."""
    kind_map = {
        "edit_or_msgview": "Edit",
        "control": "Button",
        "button": "Button",
        "image": "Image",
        "label": "Label",
    }
    for item in entry.get("components", []):
        target = item.get("target_ctrl") or f"ctrl_{item.get('control_id', 'x')}"
        # Normalize target_ctrl: this[54] -> this+216, *(_DWORD *)(this + 1636) -> this+1636
        m_off = re.search(r"this\s*\+\s*(\d+)", target)
        m_idx = re.search(r"this\[(\d+)\]", target)
        if m_off:
            key = f"this+{m_off.group(1)}"
        elif m_idx:
            key = f"this+{int(m_idx.group(1)) * 4}"
        else:
            key = target
        ctype = kind_map.get(item.get("kind", ""), "Unknown")
        comp = comps.get(key)
        if not comp:
            comp = UIComponent(key, ctype)
            comps[key] = comp
        elif comp.comp_type == "Unknown":
            comp.comp_type = ctype
        for attr in ("x", "y", "w", "h", "control_id"):
            val = item.get(attr)
            if val is not None:
                comp.attrs[attr] = str(val)
        if item.get("sprite"):
            comp.assets["sprite"] = str(item["sprite"])
        if item.get("debug_name") and item["debug_name"] != "dword_C10540":
            comp.props["text"] = str(item["debug_name"])
        if item.get("max_len") is not None:
            comp.props["max_len"] = str(item["max_len"])
        if item.get("flags_2") and "0x700" in str(item["flags_2"]):
            comp.props["password"] = "true"


def build_xml(
    func_name: str,
    components: dict[str, UIComponent],
    dialogs: dict[str, dict],
) -> str:
    """Build a formatted XML string for the screen and its discovered dialogs."""
    # Map trigger_func -> dialog_func for cross-referencing in <Event>
    trigger_to_dialog = {
        info["trigger_func"]: dlg_func for dlg_func, info in dialogs.items()
    }

    screen_el = ET.Element("Screen", name=func_name, source_func=func_name)
    comps_el = ET.SubElement(screen_el, "Components")
    serialize_components_tree(comps_el, components, trigger_to_dialog)

    if dialogs:
        dialogs_el = ET.SubElement(screen_el, "Dialogs")
        for dlg_func, info in dialogs.items():
            dlg_el = ET.SubElement(
                dialogs_el,
                "Dialog",
                name=info.get("class_name", dlg_func),
                source_func=dlg_func,
                trigger_func=info["trigger_func"],
            )
            dlg_comps_el = ET.SubElement(dlg_el, "Components")
            serialize_components_tree(dlg_comps_el, info["components"])

    raw_xml = ET.tostring(screen_el, encoding="utf-8")
    return minidom.parseString(raw_xml).toprettyxml(indent="  ")


def main():
    arg_parser = argparse.ArgumentParser(
        description="Extract UI components and dialogs from a decompiled C function to XML."
    )
    arg_parser.add_argument("-i", "--input", required=True, help="Path to the decompiled C file")
    arg_parser.add_argument("-f", "--func", required=True, help="Root screen function name")
    arg_parser.add_argument("-o", "--output", required=True, help="Path to output XML file")
    arg_parser.add_argument(
        "-e", "--extra-funcs", nargs="*", default=[], help="Additional screen functions (Init, UpdateLayout, OnRender, OnCommand)"
    )
    arg_parser.add_argument(
        "--name", default=None, help="Optional screen name override in XML"
    )
    arg_parser.add_argument(
        "-d", "--max-depth", type=int, default=2, help="Max call-graph depth for dialog discovery"
    )
    arg_parser.add_argument(
        "--ui-dump",
        default="docs/migration/ui_dump_all.json",
        help="Optional ui_dump_all.json path to enrich dialog child components",
    )
    args = arg_parser.parse_args()

    with open(args.input, "rb") as f:
        raw_bytes = f.read()

    target_funcs = [args.func] + [fn for fn in args.extra_funcs if fn != args.func]

    # For large decompiled files (e.g. ca.exe.c), extract only needed function slices + callees
    if len(raw_bytes) > 1_000_000:
        func_index = _index_functions(raw_bytes)
        collected: dict[str, bytes] = {}
        queue = list(target_funcs)
        depth_map = {fn: 0 for fn in target_funcs}
        while queue:
            fn = queue.pop(0)
            if fn in collected:
                continue
            sl = extract_function_slice(raw_bytes, fn, func_index)
            if not sl:
                continue
            collected[fn] = sl
            d = depth_map.get(fn, 0)
            if d < args.max_depth + 1:
                for callee in re.findall(rb"\b(sub_[0-9A-Fa-f]+)\(", sl):
                    cname = callee.decode("ascii")
                    if cname not in collected and cname not in depth_map:
                        depth_map[cname] = d + 1
                        queue.append(cname)
        source_bytes = b"\n\n".join(collected.values())
    else:
        source_bytes = raw_bytes

    c_language = Language(tsc.language())
    parser = Parser(c_language)
    tree = parser.parse(source_bytes)

    func_node = find_function_node(tree.root_node, args.func, source_bytes)
    if not func_node:
        print(f"Error: Function '{args.func}' not found in '{args.input}'.")
        return

    components = extract_components(func_node, source_bytes)
    shared_aliases: dict[str, str] = {}
    for extra_fn in args.extra_funcs:
        extra_node = find_function_node(tree.root_node, extra_fn, source_bytes)
        if extra_node:
            extract_ida_patterns(get_node_text(extra_node, source_bytes), components, shared_aliases)

    # Trace event handlers and extra_funcs recursively to discover dynamically opened dialogs
    all_dialogs: dict[str, dict] = {}
    visited_funcs = {args.func}

    for target_func in list(comp.events.values() for comp in components.values()):
        for fn in target_func:
            all_dialogs.update(
                find_dialogs_recursive(
                    tree.root_node, fn, source_bytes, max_depth=args.max_depth, visited_funcs=visited_funcs
                )
            )
    for extra_fn in args.extra_funcs:
        all_dialogs.update(
            find_dialogs_recursive(
                tree.root_node, extra_fn, source_bytes, max_depth=args.max_depth, visited_funcs=visited_funcs
            )
        )

    ui_dump_index = _load_ui_dump_index(args.ui_dump)
    for dlg_func, info in all_dialogs.items():
        entry = _resolve_dialog_from_ui_dump(info["components"], ui_dump_index)
        if entry:
            info["class_name"] = entry.get("class", dlg_func)
            _merge_ui_dump_components(entry, info["components"])

    screen_name = args.name or args.func
    xml_output = build_xml(screen_name, components, all_dialogs)

    out_dir = os.path.dirname(os.path.abspath(args.output))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(xml_output)

    print(
        f"Extracted {len(components)} components and {len(all_dialogs)} dialogs "
        f"from '{screen_name}' to '{args.output}'."
    )


if __name__ == "__main__":
    main()