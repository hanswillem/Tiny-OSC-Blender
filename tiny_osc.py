bl_info = {
    "name": "Tiny OSC",
    "author": "Hans Willem Gijzel & Cursor A.I.",
    "version": (2, 0, 0),
    "blender": (5, 0, 0),
    "location": "View3D > Sidebar > TD Osc",
    "description": "Receive OSC and map message addresses to arbitrary Blender properties via absolute datapaths.",
    "category": "Animation",
}

import errno
import re
import socket
import struct
import threading
import time

import bpy

from typing import Dict

# --- Config ---
DEBUG = False  # set True for console logs
APPLY_INTERVAL = 0.016  # seconds; ~60 Hz continuous application
OSC_HOST = "127.0.0.1"  # localhost only
DEFAULT_OSC_ADDRESS = "OSC Address"
DEFAULT_DATAPATH = "Blender Full Data Path"

# --- Module state ---
_rx_thread = None
_stop_flag = False
_lock = threading.Lock()
_last_packet_at = None
_listener_status = "Starting"
_mapping_values: Dict[str, float] = {}
_current_port = 10000
_rx_values: Dict[str, float] = {}
_sock = None
_last_keyed_frame: Dict[str, int] = {}

# --- Minimal OSC parsing with bundle support and f/i/d ---


def _pad4(n):
    return (4 - (n % 4)) % 4


def _parse_msg(buf: bytes):
    i0 = buf.find(b"\x00")
    if i0 < 0:
        raise ValueError("no addr nul")
    addr = buf[:i0].decode("utf-8", "ignore")
    p = i0 + 1 + _pad4(i0 + 1)

    i1rel = buf[p:].find(b"\x00")
    if i1rel < 0:
        raise ValueError("no typetags nul")
    i1 = p + i1rel
    tags = buf[p:i1].decode("utf-8", "ignore")
    p = i1 + 1 + _pad4((i1 - 0) + 1)
    if not tags.startswith(","):
        raise ValueError("bad typetags")

    args = []
    for t in tags[1:]:
        if t == "f":
            if p + 4 > len(buf):
                raise ValueError("truncated float argument")
            args.append(struct.unpack(">f", buf[p : p + 4])[0])
            p += 4
        elif t == "i":
            if p + 4 > len(buf):
                raise ValueError("truncated int argument")
            args.append(float(struct.unpack(">i", buf[p : p + 4])[0]))
            p += 4
        elif t == "d":
            if p + 8 > len(buf):
                raise ValueError("truncated double argument")
            args.append(struct.unpack(">d", buf[p : p + 8])[0])
            p += 8
        else:
            raise ValueError(f"unsupported type {t!r}")
    return addr, args


def _parse_osc(buf: bytes):
    if buf.startswith(b"#bundle\x00"):
        if len(buf) < 16:
            return
        p = 16  # "#bundle\0" (8) + timetag (8)
        while p + 4 <= len(buf):
            (sz,) = struct.unpack(">i", buf[p : p + 4])
            p += 4
            if sz <= 0 or p + sz > len(buf):
                break
            msg = buf[p : p + sz]
            p += sz
            try:
                yield _parse_msg(msg)
            except Exception as exc:
                if DEBUG:
                    print(f"[OSC] Ignored malformed bundled message: {exc}")
                continue
    else:
        try:
            yield _parse_msg(buf)
        except Exception as exc:
            if DEBUG:
                print(f"[OSC] Ignored malformed message: {exc}")


# --- Network listener thread ---


def _listener():
    global _last_packet_at, _listener_status, _sock
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _sock = sock
        sock.bind((OSC_HOST, _current_port))
        sock.settimeout(0.1)
        _listener_status = "Waiting"
        if DEBUG:
            print(f"[OSC] Listening {OSC_HOST}:{_current_port}")
    except OSError as e:
        if sock is not None:
            sock.close()
        _sock = None
        _listener_status = "Port in use" if e.errno == errno.EADDRINUSE else "Listener error"
        print(f"[OSC] Failed to bind {OSC_HOST}:{_current_port} -> {e}")
        return

    try:
        while not _stop_flag:
            try:
                data, _ = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                if not _stop_flag:
                    _listener_status = "Listener error"
                break

            for addr, args in _parse_osc(data):
                with _lock:
                    _last_packet_at = time.monotonic()
                if args:
                    v = float(args[0])
                    with _lock:
                        _rx_values[addr] = v
                    if DEBUG:
                        print(f"[OSC] {addr} {v}")
    finally:
        try:
            sock.close()
        except Exception:
            pass
        _sock = None
        if DEBUG:
            print("[OSC] Socket closed")


# --- Continuous apply timer (always while running) ---


def _apply_timer():
    if _stop_flag:
        return None

    wm = bpy.context.window_manager if bpy.context is not None else None
    scn = bpy.context.scene if bpy.context is not None else None
    if wm is None or scn is None or not getattr(wm, "oscrec_running", False):
        return APPLY_INTERVAL

    # Snapshot and clear received values so only fresh packets affect this tick
    with _lock:
        _snapshot_rx = dict(_rx_values)
        _rx_values.clear()

    # Apply incoming values to each configured mapping (absolute datapaths)
    mappings = getattr(scn, "oscrec_mappings", [])
    addresses = {_mapping_address(item) for item in mappings}
    for addr in _mapping_values.keys() - addresses:
        del _mapping_values[addr]
    for addr in addresses & _snapshot_rx.keys():
        _mapping_values[addr] = _snapshot_rx[addr]
    did_apply_any = False
    for item in mappings:
        if not item.enabled:
            continue
        addr = _mapping_address(item)
        # Only apply if we have a fresh value for this address in this tick
        val = _snapshot_rx.get(addr)
        if val is None:
            continue
        for target in _mapping_targets(item):
            try:
                _apply_mapping_value(target, val * target.scale + target.offset)
                did_apply_any = True
            except Exception as e:
                print(f"[OSC] Failed to set datapath '{target.datapath}': {e}")
                continue

            # Optional keyframe recording on each frame while playing
            if getattr(wm, "oscrec_record_keys", False):
                playing = getattr(bpy.context.screen, "is_animation_playing", False)
                if playing:
                    frame = bpy.context.scene.frame_current
                    key = f"{target.datapath}"
                    if _last_keyed_frame.get(key) != frame:
                        try:
                            _insert_keyframe_for_absolute(target.datapath, frame)
                            _last_keyed_frame[key] = frame
                        except Exception as e:
                            print(f"[OSC] Keyframe failed for '{target.datapath}': {e}")

    # If playback stopped, auto-disable Record Keyframes so UI and mute state stay consistent
    try:
        if getattr(wm, "oscrec_record_keys", False):
            playing = getattr(bpy.context.screen, "is_animation_playing", False)
            if not playing:
                wm.oscrec_record_keys = False
    except Exception:
        pass

    # Batch depsgraph update after applying all values
    try:
        if did_apply_any and bpy.context and bpy.context.view_layer:
            bpy.context.view_layer.update()
    except Exception:
        pass

    # Ping UI to redraw so status updates
    _redraw_editors()
    return APPLY_INTERVAL


def _mapping_address(item):
    address = item.address.strip()
    return "/" + address if address and not address.startswith("/") else address


def _connection_status(running):
    if not running:
        return "Off"
    status = _listener_status
    if status in {"Listener error", "Port in use"}:
        return status
    with _lock:
        packet_at = _last_packet_at
    if packet_at is None:
        return status
    if time.monotonic() - packet_at < 2.0:
        return "Receiving"
    return "Idle"


def _mapping_targets(item):
    address = item.address.strip()
    if not address or address == DEFAULT_OSC_ADDRESS:
        return
    for target in (item, *item.extra_targets):
        path = target.datapath.strip()
        if path and path != DEFAULT_DATAPATH:
            yield target


def _split_expr_index(expr: str):
    """Split a trailing [index] from a full python-style expression.
    Returns (base_expr, index_or_None)."""
    if expr.endswith("]"):
        lb = expr.rfind("[")
        if lb != -1:
            idx_str = expr[lb + 1 : -1]
            if idx_str.isdigit():
                return expr[:lb], int(idx_str)
    return expr, None


def _find_last_attr_dot(expr: str) -> int:
    """Return index of the last attribute dot (.) not inside brackets or quotes; -1 if none."""
    depth = 0
    in_str = False
    str_ch = ""
    last_dot = -1
    i = 0
    while i < len(expr):
        ch = expr[i]
        if in_str:
            if ch == str_ch:
                in_str = False
            elif ch == "\\" and i + 1 < len(expr):
                i += 1  # skip escaped char
        else:
            if ch in ('"', "'"):
                in_str = True
                str_ch = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth = max(0, depth - 1)
            elif ch == "." and depth == 0:
                last_dot = i
        i += 1
    return last_dot


def _split_owner_and_attr(base_expr: str):
    """Split owner python expr and attribute name from a base expression without [index]."""
    dot = _find_last_attr_dot(base_expr)
    if dot == -1:
        # e.g. base_expr could be just an attribute on a top-level object without dot (unlikely)
        raise ValueError(f"Cannot determine owner for expression: {base_expr}")
    owner_expr = base_expr[:dot]
    attr = base_expr[dot + 1 :]
    return owner_expr, attr


def _eval_expr(expr: str):
    return eval(expr, {"__builtins__": {}, "bpy": bpy}, {})


def _assign_abs_expr(abs_expr: str, value):
    """Assign to an absolute Python/RNA expression safely, e.g.
    bpy.data.objects["Cube"].modifiers["Array"]["Socket_5"] = value
    """
    exec(f"{abs_expr} = __v", {"__builtins__": {}, "bpy": bpy, "__v": value}, {})


def _resolve_owner_attr_idx(abs_expr: str):
    """From an absolute expression like bpy.data.objects["Cube"].rotation_euler[2]
    return (owner_object, attr_name, index_or_None)."""
    base_expr, idx = _split_expr_index(abs_expr)
    owner_expr, attr = _split_owner_and_attr(base_expr)
    owner = _eval_expr(owner_expr)
    return owner, attr, idx


def _tokenize_abs_expr(expr: str):
    """Tokenize an absolute expression into name/attr/index tokens for progressive evaluation."""
    tokens = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == ".":
            # attribute token after dot
            i += 1
            j = i
            while j < n and (expr[j].isalnum() or expr[j] == "_"):
                j += 1
            tokens.append(("attr", expr[i:j]))
            i = j
        elif ch == "[":
            # bracket/index token, handle nested brackets and quoted strings
            start = i
            i += 1
            depth = 1
            in_str = False
            str_ch = ""
            while i < n and depth > 0:
                c = expr[i]
                if in_str:
                    if c == str_ch:
                        in_str = False
                    elif c == "\\" and i + 1 < n:
                        i += 1
                else:
                    if c in ('"', "'"):
                        in_str = True
                        str_ch = c
                    elif c == "[":
                        depth += 1
                    elif c == "]":
                        depth -= 1
                i += 1
            tokens.append(("index", expr[start:i]))
        else:
            # initial name token (e.g., bpy)
            j = i
            while j < n and (expr[j].isalnum() or expr[j] == "_"):
                j += 1
            tokens.append(("name", expr[i:j]))
            i = j
    return tokens


def _join_tokens(tokens, start: int, end: int):
    out = []
    for k in range(start, end):
        kind, val = tokens[k]
        if kind == "name":
            out.append(val)
        elif kind == "attr":
            out.append(".")
            out.append(val)
        else:
            out.append(val)
    return "".join(out)


def _split_datapath_and_index(dp: str):
    """Split trailing numeric [index] from a Blender data_path string."""
    if dp.endswith("]"):
        lb = dp.rfind("[")
        if lb != -1:
            inner = dp[lb + 1 : -1]
            if inner.isdigit():
                return dp[:lb], int(inner)
    return dp, None


def _resolve_id_owner_and_datapath(abs_expr: str):
    """Return (id_owner, data_path, index_or_None) suitable for keyframe_insert.
    Finds the nearest ID owner in the absolute expression and builds a Blender data_path relative to it."""
    tokens = _tokenize_abs_expr(abs_expr)
    id_owner = None
    id_owner_tok_index = -1
    for k in range(len(tokens)):
        prefix = _join_tokens(tokens, 0, k + 1)
        try:
            obj = _eval_expr(prefix)
        except Exception:
            break
        if hasattr(obj, "keyframe_insert") or hasattr(obj, "animation_data"):
            id_owner = obj
            id_owner_tok_index = k
    if id_owner is None:
        # Fallback to previous resolver
        owner, attr, idx = _resolve_owner_attr_idx(abs_expr)
        return owner, attr, idx
    # Suffix data_path from remaining tokens
    dp = _join_tokens(tokens, id_owner_tok_index + 1, len(tokens))
    # Remove a leading '.' if the first remaining token is an attribute
    if dp.startswith("."):
        dp = dp[1:]
    data_path, idx = _split_datapath_and_index(dp)
    return id_owner, data_path, idx


def _coerce_for_target(owner, attr: str, idx, value_f: float):
    # Determine target RNA type when AUTO
    def infer_target_type():
        try:
            prop = owner.bl_rna.properties.get(attr)
            if prop is None:
                # Attribute may be on nested RNA or custom; fallback to current value type
                cur = getattr(owner, attr)
                if idx is None:
                    return type(cur)
                else:
                    return type(cur[idx])
            subtype = prop.type  # 'BOOLEAN', 'INT', 'FLOAT', 'ENUM', etc.
            return subtype
        except Exception:
            try:
                cur = getattr(owner, attr)
                return type(cur if idx is None else cur[idx])
            except Exception:
                return float

    target = infer_target_type()
    # Handle RNA prop type strings
    if isinstance(target, str):
        t = target
    else:
        t = target.__name__ if hasattr(target, "__name__") else str(target)
    t = t.upper()
    if "BOOL" in t:
        return bool(value_f > 0.0)
    if "INT" in t:
        return int(round(value_f))
    # ENUM and others: cast to int index when close to int; else pass float
    if "ENUM" in t:
        return int(round(value_f))
    return float(value_f)


def _coerce_for_target_abs(abs_expr: str, value_f: float):
    """Coerce based on the current value type at abs_expr. Works for bracketed datapaths."""
    try:
        cur = _eval_expr(abs_expr)
    except Exception:
        return float(value_f)
    # If cur is a bool-like
    if isinstance(cur, bool):
        return bool(value_f > 0.0)
    # If cur is an int-like (but not bool)
    if isinstance(cur, int) and not isinstance(cur, bool):
        return int(round(value_f))
    # Enum properties often expose strings; try to coerce to nearest int index if numeric, else pass through
    if isinstance(cur, str):
        # We cannot derive enum identifiers without RNA; best effort: keep as current when value close to 0/1.
        # Prefer leaving strings unchanged unless a mapping specifically expects indices.
        return cur
    # Fallback to float for vectors and floats
    try:
        return float(value_f)
    except Exception:
        return value_f


def _apply_mapping_value(item, value_f: float):
    owner, attr, idx = _resolve_owner_attr_idx(item.datapath)
    # If attr contains bracketed access, use direct expression assignment to support collections
    if ("[" in attr) or ("]" in attr):
        coerced = _coerce_for_target_abs(item.datapath, value_f)
        _assign_abs_expr(item.datapath, coerced)
        _force_owner_update(owner)
        return
    coerced = _coerce_for_target(owner, attr, idx, value_f)
    if idx is None:
        setattr(owner, attr, coerced)
    else:
        vec = getattr(owner, attr)
        vec[idx] = coerced
    _force_owner_update(owner)


def _insert_keyframe_for_absolute(abs_expr: str, frame: int):
    owner, data_path, idx = _resolve_id_owner_and_datapath(abs_expr)
    if idx is None:
        owner.keyframe_insert(data_path=data_path, frame=frame)
    else:
        owner.keyframe_insert(data_path=data_path, index=idx, frame=frame)
    try:
        wm = bpy.context.window_manager if bpy.context is not None else None
        if wm and getattr(wm, "oscrec_record_keys", False):
            _set_fcurve_mute_for_path(
                owner, data_path, (idx if idx is not None else 0), True
            )
    except Exception:
        pass


def _get_fcurve(id_owner, data_path: str, array_index: int):
    ad = getattr(id_owner, "animation_data", None)
    if not ad or not ad.action:
        return None
    fcurves = getattr(ad.action, "fcurves", None)
    if fcurves is None:
        return None
    for fc in fcurves:
        if fc.data_path == data_path and fc.array_index == array_index:
            return fc
    return None


def _set_fcurve_mute_for_path(id_owner, data_path: str, array_index: int, mute: bool):
    fc = _get_fcurve(id_owner, data_path, array_index)
    if fc is not None:
        fc.mute = mute


def _set_fcurve_mute_for_absolute(abs_expr: str, mute: bool):
    try:
        owner, data_path, idx = _resolve_id_owner_and_datapath(abs_expr)
        if idx is None:
            _set_fcurve_mute_for_path(owner, data_path, 0, mute)
        else:
            _set_fcurve_mute_for_path(owner, data_path, idx, mute)
    except Exception:
        pass


def _apply_mute_state_all(scn, mute: bool):
    try:
        for item in getattr(scn, "oscrec_mappings", []):
            for target in _mapping_targets(item):
                _set_fcurve_mute_for_absolute(target.datapath, mute)
    except Exception:
        pass


def _redraw_editors():
    try:
        scr = bpy.context.screen
        if not scr:
            return
        for area in scr.areas:
            if area.type in {"GRAPH_EDITOR", "DOPESHEET_EDITOR", "VIEW_3D", "TIMELINE"}:
                area.tag_redraw()
    except Exception:
        pass


def _force_owner_update(owner):
    """Tag the relevant ID datablock for update. Depsgraph update is batched per tick."""
    # Tag the relevant ID datablock for update
    try:
        owner.update_tag(refresh={"DATA"})
    except Exception:
        try:
            id_owner = getattr(owner, "id_data", None)
            if id_owner is not None:
                id_owner.update_tag(refresh={"DATA"})
        except Exception:
            pass


def _set_playback_running(should_play: bool):
    try:
        scr = bpy.context.screen
        if not scr:
            return
        playing = scr.is_animation_playing
        if should_play == playing:
            return
        if bpy.ops.screen.animation_play.poll():
            bpy.ops.screen.animation_play()
    except Exception:
        pass


def _record_toggle_update(self, context):
    wm = context.window_manager
    scn = context.scene
    _apply_mute_state_all(scn, wm.oscrec_record_keys)
    _set_playback_running(wm.oscrec_record_keys)
    # If we just turned recording off, unmute to resume live evaluation
    if not wm.oscrec_record_keys:
        _apply_mute_state_all(scn, False)
    _redraw_editors()


# --- Toggle logic via a BoolProperty with update callback ---


def _start_system():
    global _rx_thread, _stop_flag, _current_port, _listener_status
    _stop_flag = False
    # Read the desired port from UI properties if available
    try:
        scn = bpy.context.scene if bpy.context is not None else None
        if scn is not None:
            _current_port = int(getattr(scn, "oscrec_port", _current_port))
    except Exception:
        pass
    if _rx_thread is None or not _rx_thread.is_alive():
        _listener_status = "Starting"
        _rx_thread = threading.Thread(target=_listener, name="OSC_RX", daemon=True)
        _rx_thread.start()
    # start/update timer (idempotent; re-registering is fine)
    try:
        bpy.app.timers.unregister(_apply_timer)
    except Exception:
        pass
    bpy.app.timers.register(
        _apply_timer, first_interval=APPLY_INTERVAL, persistent=True
    )
    print(f"[OSC] Active on {OSC_HOST}:{_current_port}")


def _stop_system():
    global _last_packet_at, _rx_thread, _sock, _stop_flag
    _stop_flag = True
    # Force-break the listener by closing the socket immediately
    try:
        if _sock is not None:
            _sock.close()
    except Exception:
        pass
    try:
        if _rx_thread is not None:
            _rx_thread.join(timeout=1.0)
    except Exception:
        pass
    _rx_thread = None
    try:
        bpy.app.timers.unregister(_apply_timer)
    except Exception:
        pass
    try:
        _last_keyed_frame.clear()
    except Exception:
        pass
    _mapping_values.clear()
    # Clear activity for the next listen session
    try:
        with _lock:
            _rx_values.clear()
            _last_packet_at = None
    except Exception:
        pass
    # Turn off recording toggle and unmute curves
    try:
        wm = bpy.context.window_manager if bpy.context is not None else None
        if wm is not None:
            wm.oscrec_record_keys = False
            _set_playback_running(False)
            scn = bpy.context.scene if bpy.context is not None else None
            if scn is not None:
                _apply_mute_state_all(scn, False)
        _redraw_editors()
    except Exception:
        pass
    print("[OSC] Stopped.")


def _toggle_update(self, context):
    running = context.window_manager.oscrec_running
    if running:
        _start_system()
    else:
        _stop_system()


def _port_update(self, context):
    """Restart listener if the port changes while running."""
    try:
        if context.window_manager.oscrec_running:
            _stop_system()
            _start_system()
    except Exception:
        pass


# --- UI Panel ---
def _mapping_detail_row(layout):
    row = layout.row(align=True)
    gutter = row.column(align=True)
    gutter.ui_units_x = 1.0
    return gutter, row.row(align=True)


class OSCREC_PT_panel(bpy.types.Panel):
    bl_label = "Tiny OSC"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Tiny OSC"

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        scn = context.scene
        col = layout.column(align=True)
        # Localhost UDP port
        col.label(text=f"OSC input: {_connection_status(wm.oscrec_running).lower()}")
        col.prop(scn, "oscrec_port", text="")
        # Start/Stop toggle
        col.prop(wm, "oscrec_running", text="Listen", toggle=True)
        col.separator()
        col.label(text="Mappings:")
        col.operator("oscrec.mapping_add", text="", icon="ADD")
        col.separator()
        # Mapping list
        for i, item in enumerate(scn.oscrec_mappings):
            group = col.column(align=True)
            # Header row: fold toggle, name text field expands to fill, delete button at far right
            header = group.row(align=True)
            # Backward compatibility: initialize name if empty
            if not getattr(item, "name", ""):
                try:
                    item.name = f"Mapping {i + 1}"
                except Exception:
                    pass
            # Foldout toggle
            header.prop(
                item,
                "expanded",
                text="",
                icon=(
                    "DOWNARROW_HLT" if getattr(item, "expanded", True) else "RIGHTARROW"
                ),
                emboss=False,
            )
            header.prop(item, "name", text="")
            header.prop(
                item,
                "enabled",
                text="",
                icon=("HIDE_OFF" if item.enabled else "HIDE_ON"),
                icon_only=True,
                emboss=False,
            )
            op = header.operator(
                "oscrec.mapping_remove", text="", icon="X", emboss=False
            )
            op.index = i
            # Fields underneath (only visible when expanded)
            if getattr(item, "expanded", True):
                group.separator(factor=0.5)
                block_gutter, block_row = _mapping_detail_row(group)
                block_gutter.label(text="")
                details = block_row.column(align=True)
                address_gutter, address_row = _mapping_detail_row(details)
                address_gutter.label(text="")
                address_row.prop(item, "address_display", text="")
                for target_index, target in enumerate((item, *item.extra_targets), start=-1):
                    if target_index >= 0:
                        details.separator(factor=0.5)
                    gutter, path_row = _mapping_detail_row(details)
                    gutter.prop(
                        target, "show_transform", text="", emboss=False,
                        icon="DOWNARROW_HLT" if target.show_transform else "RIGHTARROW",
                    )
                    path_row.prop(target, "datapath", text="")
                    picker = path_row.operator(
                        "oscrec.pick_datapath", text="", icon="EYEDROPPER"
                    )
                    picker.index = i
                    picker.target_index = target_index
                    if target_index == -1:
                        path_row.operator("oscrec.target_add", text="", icon="ADD").index = i
                    else:
                        remove = path_row.operator("oscrec.target_remove", text="", icon="X")
                        remove.index = i
                        remove.target_index = target_index
                    if target.show_transform:
                        gutter, transform_row = _mapping_detail_row(details)
                        gutter.label(text="")
                        transform_row.prop(target, "scale", text="Scale")
                        transform_row.prop(target, "offset", text="Offset")
            # Add spacing after each mapping box for visual separation
            col.separator()
        col.label(text="Record:")
        # Record toggle (only available when running)
        row = col.row(align=True)
        row.enabled = wm.oscrec_running and len(scn.oscrec_mappings) > 0
        row.prop(wm, "oscrec_record_keys", text="Bake Keyframes", toggle=True)


# --- Registration ---
class OSCREC_PG_Target(bpy.types.PropertyGroup):
    show_transform: bpy.props.BoolProperty(
        name="Show Scale and Offset",
        description="Show or hide the scale and offset controls for this data path",
        default=False,
    )
    scale: bpy.props.FloatProperty(
        name="Scale",
        description="Multiply the incoming OSC value by this amount",
        default=1.0,
        precision=3,
    )
    offset: bpy.props.FloatProperty(
        name="Offset",
        description="Add this amount after scaling the incoming OSC value",
        default=0.0,
        precision=3,
    )
    datapath: bpy.props.StringProperty(
        name="Blender Full Data Path",
        description="The full data path to map to",
        default=DEFAULT_DATAPATH,
    )


class OSCREC_PG_Mapping(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(
        name="Name",
        description="Display name for this mapping.",
        default="",
    )
    expanded: bpy.props.BoolProperty(
        name="Expanded",
        description="Show mapping details",
        default=True,
    )
    enabled: bpy.props.BoolProperty(
        name="Enabled",
        description="Enable this mapping",
        default=True,
    )
    address: bpy.props.StringProperty(
        name="OSC Address",
        description="The address to listen to.",
        default=DEFAULT_OSC_ADDRESS,
    )
    def _get_address_display(self):
        value = _mapping_values.get(_mapping_address(self))
        return self.address if value is None else f"{self.address} ({value:.3f})"

    def _set_address_display(self, text):
        # The value may have changed while Blender's text editor was open.
        # Parentheses without a preceding space can still be part of an OSC address.
        self.address = re.sub(r" \((?:-?\d+\.\d{3}|-?inf|nan)\)$", "", text)

    address_display: bpy.props.StringProperty(
        name="OSC Address",
        description="Edit the OSC address. The last received value appears in parentheses",
        get=_get_address_display,
        set=_set_address_display,
        options={"SKIP_SAVE"},
    )

    show_transform: bpy.props.BoolProperty(
        name="Show Scale and Offset",
        description="Show or hide the scale and offset controls for this data path",
        default=False,
    )
    scale: bpy.props.FloatProperty(
        name="Scale",
        description="Multiply the incoming OSC value by this amount",
        default=1.0,
        precision=3,
    )
    offset: bpy.props.FloatProperty(
        name="Offset",
        description="Add this amount after scaling the incoming OSC value",
        default=0.0,
        precision=3,
    )
    datapath: bpy.props.StringProperty(
        name="Blender Full Data Path",
        description="The full data path to map to.",
        default=DEFAULT_DATAPATH,
    )
    extra_targets: bpy.props.CollectionProperty(type=OSCREC_PG_Target)


class OSCREC_OT_pick_datapath(bpy.types.Operator):
    bl_idname = "oscrec.pick_datapath"
    bl_label = "Pick Blender Property"
    bl_description = "Click a numeric property to capture its full data path; Esc cancels"
    bl_options = {"INTERNAL", "UNDO"}

    index: bpy.props.IntProperty(default=-1)

    target_index: bpy.props.IntProperty(default=-1)

    def invoke(self, context, event):
        if not 0 <= self.index < len(context.scene.oscrec_mappings):
            return {"CANCELLED"}
        item = context.scene.oscrec_mappings[self.index]
        if not -1 <= self.target_index < len(item.extra_targets):
            return {"CANCELLED"}
        self._target = item if self.target_index == -1 else item.extra_targets[self.target_index]
        self._window = context.window
        self._workspace = context.workspace
        self._window.cursor_modal_set("EYEDROPPER")
        self._workspace.status_text_set("Pick a numeric property • Left click to confirm • Esc to cancel")
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def _finish(self):
        self._window.cursor_modal_restore()
        self._workspace.status_text_set(None)
        _redraw_editors()

    def modal(self, context, event):
        if event.type in {"ESC", "RIGHTMOUSE"}:
            self._finish()
            return {"CANCELLED"}
        if event.type == "LEFTMOUSE":
            if event.value != "PRESS":
                return {"RUNNING_MODAL"}
            # Let mouse moves reach Blender so the hovered UI property is active.
            # Override the region because a modal operator retains its starting area.
            for area in self._window.screen.areas:
                for region in area.regions:
                    if not (region.x <= event.mouse_x < region.x + region.width
                            and region.y <= event.mouse_y < region.y + region.height):
                        continue
                    clipboard = context.window_manager.clipboard
                    try:
                        with context.temp_override(window=self._window, area=area, region=region):
                            if not bpy.ops.ui.copy_data_path_button.poll():
                                continue
                            outcome = bpy.ops.ui.copy_data_path_button(full_path=True)
                            if "FINISHED" not in outcome:
                                continue
                            path = context.window_manager.clipboard
                        value = _eval_expr(path)
                        if not isinstance(value, (float, int, bool)):
                            self.report({"WARNING"}, "Pick a single numeric value, such as Location X")
                            return {"RUNNING_MODAL"}
                        self._target.datapath = path
                    except (RuntimeError, ValueError, TypeError, ReferenceError, AttributeError, KeyError, IndexError) as exc:
                        self.report({"WARNING"}, f"Cannot pick this property: {exc}")
                        return {"RUNNING_MODAL"}
                    finally:
                        context.window_manager.clipboard = clipboard
                    self._finish()
                    return {"FINISHED"}
            self.report({"WARNING"}, "Hover a numeric property and click to pick it")
            return {"RUNNING_MODAL"}
        if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "MIDDLEMOUSE"}:
            return {"PASS_THROUGH"}
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        self._finish()


class OSCREC_OT_mapping_add(bpy.types.Operator):
    bl_idname = "oscrec.mapping_add"
    bl_label = "Add Mapping"
    bl_options = {"INTERNAL", "UNDO"}
    bl_description = "Add a new OSC mapping."

    def execute(self, context):
        scn = context.scene
        new_item = scn.oscrec_mappings.add()
        # Default name: "Mapping N" where N is 1-based index
        try:
            new_item.name = f"Mapping {len(scn.oscrec_mappings)}"
            new_item.expanded = True
        except Exception:
            pass
        scn.oscrec_mappings_index = len(scn.oscrec_mappings) - 1
        return {"FINISHED"}


class OSCREC_OT_mapping_remove(bpy.types.Operator):
    bl_idname = "oscrec.mapping_remove"
    bl_label = "Remove"
    bl_description = "Remove this mapping."
    bl_options = {"INTERNAL", "UNDO"}

    index: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        scn = context.scene
        idx = self.index if self.index >= 0 else scn.oscrec_mappings_index
        if 0 <= idx < len(scn.oscrec_mappings):
            scn.oscrec_mappings.remove(idx)
            scn.oscrec_mappings_index = min(idx, len(scn.oscrec_mappings) - 1)
        return {"FINISHED"}


class OSCREC_OT_target_add(bpy.types.Operator):
    bl_idname = "oscrec.target_add"
    bl_label = "Add Data Path"
    bl_description = "Add another Blender property for this OSC address"
    bl_options = {"INTERNAL", "UNDO"}

    index: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        mappings = context.scene.oscrec_mappings
        if not 0 <= self.index < len(mappings):
            return {"CANCELLED"}
        mappings[self.index].extra_targets.add()
        return {"FINISHED"}


class OSCREC_OT_target_remove(bpy.types.Operator):
    bl_idname = "oscrec.target_remove"
    bl_label = "Remove Data Path"
    bl_options = {"INTERNAL", "UNDO"}

    index: bpy.props.IntProperty(default=-1)
    target_index: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        mappings = context.scene.oscrec_mappings
        if not 0 <= self.index < len(mappings):
            return {"CANCELLED"}
        targets = mappings[self.index].extra_targets
        if not 0 <= self.target_index < len(targets):
            return {"CANCELLED"}
        if context.window_manager.oscrec_record_keys:
            _set_fcurve_mute_for_absolute(targets[self.target_index].datapath, False)
        targets.remove(self.target_index)
        return {"FINISHED"}


classes = (
    OSCREC_PG_Target,
    OSCREC_OT_target_add,
    OSCREC_OT_target_remove,
    OSCREC_PG_Mapping,
    OSCREC_OT_pick_datapath,
    OSCREC_OT_mapping_add,
    OSCREC_OT_mapping_remove,
    OSCREC_PT_panel,
)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.WindowManager.oscrec_running = bpy.props.BoolProperty(
        name="OSC Receiver Running",
        description="Start/Stop the OSC connection",
        default=False,
        update=_toggle_update,
    )
    bpy.types.Scene.oscrec_port = bpy.props.IntProperty(
        name="Port",
        description="UDP port to listen on",
        default=_current_port,
        min=1,
        max=65535,
        update=_port_update,
    )
    bpy.types.WindowManager.oscrec_record_keys = bpy.props.BoolProperty(
        name="Record Keyframes",
        description="Record keyframes for each mapping.",
        default=False,
        update=_record_toggle_update,
    )
    bpy.types.Scene.oscrec_mappings = bpy.props.CollectionProperty(
        type=OSCREC_PG_Mapping
    )
    bpy.types.Scene.oscrec_mappings_index = bpy.props.IntProperty(default=-1)


def unregister():
    # Stop system if running
    try:
        bpy.context.window_manager.oscrec_running = False
    except Exception:
        _stop_system()
    # Remove UI + properties
    for c in reversed(classes):
        try:
            bpy.utils.unregister_class(c)
        except RuntimeError:
            pass
    if hasattr(bpy.types.WindowManager, "oscrec_running"):
        del bpy.types.WindowManager.oscrec_running
    if hasattr(bpy.types.Scene, "oscrec_port"):
        del bpy.types.Scene.oscrec_port
    if hasattr(bpy.types.WindowManager, "oscrec_record_keys"):
        del bpy.types.WindowManager.oscrec_record_keys
    if hasattr(bpy.types.Scene, "oscrec_mappings"):
        del bpy.types.Scene.oscrec_mappings
    if hasattr(bpy.types.Scene, "oscrec_mappings_index"):
        del bpy.types.Scene.oscrec_mappings_index


if __name__ == "__main__":
    register()
