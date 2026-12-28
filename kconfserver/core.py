#!/usr/bin/env python
# SPDX-FileCopyrightText: 2024-2026 Espressif Systems (Shanghai) CO LTD
# SPDX-License-Identifier: Apache-2.0
#
# Long-running server process uses stdin & stdout to communicate JSON
# with a caller
#
import json
import os
import sys
from json import JSONDecodeError
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple
from typing import Union

import rich_click as click
from esp_pylib.excepthook import install_exception_reporting
from esp_pylib.logger import log
from rich.markup import escape

import esp_kconfiglib.core as kconfiglib
import kconfgen.core as kconfgen
from esp_idf_kconfig import __version__

# Min/Max supported protocol versions
MIN_PROTOCOL_VERSION = 1
MAX_PROTOCOL_VERSION = 3


@click.command(
    help=f"kconfserver v{__version__} - Config Generation Tool",
    context_settings=dict(help_option_names=["-h", "--help"]),
)
@click.option(
    "--config",
    required=True,
    help="Project configuration settings",
)
@click.option(
    "--kconfig",
    required=True,
    help="Kconfig file with config item definitions",
)
@click.option(
    "--sdkconfig-rename",
    default=None,
    help="File with deprecated Kconfig options",
)
@click.option(
    "--env",
    multiple=True,
    metavar="NAME=VAL",
    help="Environment to set when evaluating the config file",
)
@click.option(
    "--env-file",
    type=click.File("r"),
    default=None,
    help="Optional file to load environment variables from. Contents "
    "should be a JSON object where each key/value pair is a variable.",
)
@click.option(
    "--version",
    type=int,
    default=MAX_PROTOCOL_VERSION,
    help="Set protocol version to use on initial status",
)
def main(config, kconfig, sdkconfig_rename, env, env_file, version):
    install_exception_reporting()

    if version < MIN_PROTOCOL_VERSION:
        log.warn(
            f"Version {version} is older than minimum supported protocol version {MIN_PROTOCOL_VERSION}. "
            "Client is much older than ESP-IDF version?"
        )

    if version > MAX_PROTOCOL_VERSION:
        log.warn(
            f"Version {version} is newer than maximum supported protocol version {MAX_PROTOCOL_VERSION}. "
            "Client is newer than ESP-IDF version?"
        )

    try:
        env_pairs = [(name, value) for (name, value) in (e.split("=", 1) for e in env)]
    except ValueError:
        log.die("--env arguments must each contain =. To unset an environment variable, use 'ENV='")

    for name, value in env_pairs:
        os.environ[name] = value

    if env_file is not None:
        env_vars = json.load(env_file)
        os.environ.update(env_vars)

    run_server(kconfig, config, sdkconfig_rename)


def run_server(kconfig, sdkconfig, sdkconfig_rename, default_version=MAX_PROTOCOL_VERSION):
    config = kconfiglib.Kconfig(kconfig)
    sdkconfig_renames = [sdkconfig_rename] if sdkconfig_rename else []
    sdkconfig_renames_from_env = os.environ.get("COMPONENT_SDKCONFIG_RENAMES")
    if sdkconfig_renames_from_env:
        sdkconfig_renames += sdkconfig_renames_from_env.split(";")
    if sdkconfig_renames:
        config.load_rename_files(sdkconfig_renames)
    config.load_config(sdkconfig)

    log.print("Server running, waiting for requests on stdin...", file=sys.stderr)

    config_dict = kconfgen.get_json_values(config)
    ranges_dict = get_ranges(config)
    visible_dict = get_visible(config)
    if default_version >= 3:
        defaults_dict = get_sym_default_value_dict(config)
        warnings = {sym.name: sym.warning for sym in config.unique_defined_syms if sym.warning}

    if default_version == 1:
        # V1: no 'visibility' key, send value None for any invisible item
        values_dict = dict((k, v if visible_dict[k] else False) for (k, v) in config_dict.items())
        json.dump({"version": 1, "values": values_dict, "ranges": ranges_dict}, sys.stdout)
    else:
        # V2 onwards: separate visibility from version
        resp = {
            "version": default_version,
            "values": config_dict,
            "ranges": ranges_dict,
            "visible": visible_dict,
        }

        # V3 onwards: send which values have default values
        if default_version >= 3:
            resp["defaults"] = defaults_dict
            resp["warnings"] = warnings

        json.dump(
            resp,
            sys.stdout,
        )
    sys.stdout.write("\n")
    sys.stdout.flush()

    while True:
        line = sys.stdin.readline()
        if not line:
            break
        try:
            req = json.loads(line)
        except JSONDecodeError as e:
            response = {
                "version": default_version,
                "error": [f"JSON formatting error: {e}"],
            }
            json.dump(response, sys.stdout)
            sys.stdout.write("\n")
            sys.stdout.flush()
            continue
        before = kconfgen.get_json_values(config)
        before_ranges = get_ranges(config)
        before_visible = get_visible(config)

        if "version" not in req:
            response = {
                "version": default_version,
            }
            error = ["All requests must have a 'version'"]
        else:
            if req["version"] >= 3:
                before_defaults = get_sym_default_value_dict(config)

            if "load" in req:  # load a new sdkconfig
                if req.get("version", default_version) == 1:
                    # for V1 protocol, send all items when loading new sdkconfig.
                    # (V2+ will only send changes, same as when setting an item)
                    before = {}
                    before_ranges = {}
                    before_visible = {}

                # if no new filename is supplied, use existing sdkconfig path, otherwise update the path
                if req["load"] is None:
                    req["load"] = sdkconfig
                else:
                    sdkconfig = req["load"]

            if "save" in req:
                if req["save"] is None:
                    req["save"] = sdkconfig
                else:
                    sdkconfig = req["save"]

            error = handle_request(config, req)

            after = kconfgen.get_json_values(config)
            after_ranges = get_ranges(config)
            after_visible = get_visible(config)
            if req["version"] >= 3:
                after_defaults = get_sym_default_value_dict(config)

            values_diff = diff(before, after)
            ranges_diff = diff(before_ranges, after_ranges)
            visible_diff = diff(before_visible, after_visible)
            if req["version"] >= 3:
                defaults_diff = diff(before_defaults, after_defaults)

            if req["version"] == 1:
                # V1 response, invisible items have value None
                for k in (k for (k, v) in visible_diff.items() if not v):
                    values_diff[k] = None
                response = {"version": 1, "values": values_diff, "ranges": ranges_diff}
            else:
                # V2+ response, separate visibility values
                response = {
                    "version": req["version"],
                    "values": values_diff,
                    "ranges": ranges_diff,
                    "visible": visible_diff,
                }
                if req["version"] >= 3:
                    # V3 onwards: send which values have default values
                    response["defaults"] = defaults_diff

        if error:
            for err in error:
                log.err(escape(str(err)))
            response["error"] = error
        json.dump(response, sys.stdout)
        sys.stdout.write("\n")
        sys.stdout.flush()


def get_sym_default_value_dict(config: kconfiglib.Kconfig) -> Dict[str, bool]:
    """
    Returns a dict with <config symbol>:<has active default value?> pairs.
    """
    defaults = dict()
    for sym in config.unique_defined_syms:
        defaults[sym.name] = sym.has_active_default_value()
    return defaults


def handle_request(config, req):
    if "version" not in req:
        return ["All requests must have a 'version'"]

    if req["version"] < MIN_PROTOCOL_VERSION or req["version"] > MAX_PROTOCOL_VERSION:
        return [
            f"Unsupported request version {req['version']}. "
            f"Server supports versions {MIN_PROTOCOL_VERSION}-{MAX_PROTOCOL_VERSION}"
        ]

    error = []

    if "load" in req:
        log.print(f"Loading config from {escape(req['load'])}...", file=sys.stderr, markup=False)
        try:
            config.load_config(req["load"])
        except Exception as e:
            error += [f"Failed to load from {req['load']}: {e}"]

    if "set" in req:
        handle_set(config, error, req["set"])

    if "reset" in req:
        if req["version"] >= 3:
            handle_reset(config, error, req["reset"])
        else:
            error += [f"Resetting config symbols is not supported in protocol version {req['version']}"]

    if "save" in req:
        try:
            log.print(f"Saving config to {escape(req['save'])}...", file=sys.stderr, markup=False)
            kconfgen.write_config(config, req["save"])
        except Exception as e:
            error += [f"Failed to save to {req['save']}: {e}"]

    return error


def handle_reset(config: kconfiglib.Kconfig, error: List[str], to_reset: List[str]) -> None:
    """
    Reset the config symbols to their default values.
    If a symbol is not found, add an error message to the error list.

    Special name "all" can be used to reset all symbols at once.
    """
    # Reset the whole configuration to default values
    if "all" in to_reset:
        if kconfiglib._recursively_perform_action(config.top_node, kconfiglib._restore_default):
            log.print("Reset the whole configuration to default values", file=sys.stderr, markup=False)
        else:
            error.append("Failed to reset the whole configuration to default values")
        return

    # Theoretically, both menu ID and config symbol names can be uppercase, but "-" will always be in menu IDs
    # and never in config symbol names; in symbol name, it is forbidden by the grammar. And menu ID has a signature of
    # <parent-menu-names>-<menu-name>-<filename>-<linenr> => at least one dash (between filename and linenr) will always
    # be present.
    sym_names_to_reset = set(sym_name for sym_name in to_reset if "-" not in sym_name)
    menu_ids_to_reset = set(menu_name for menu_name in to_reset if "-" in menu_name)
    remainder = set(to_reset) - sym_names_to_reset - menu_ids_to_reset
    if remainder:
        error.append(f"Some items to reset were not symbols nor menus: {','.join(remainder)}")

    missing_syms = [sym_name for sym_name in sym_names_to_reset if sym_name not in config.syms]
    missing_menus = [menu_name for menu_name in menu_ids_to_reset if menu_name not in config.menu_ids]

    if missing_syms:
        error.append(f"The following config symbol(s) were not found: {', '.join(missing_syms)}")
    if missing_menus:
        error.append(f"The following menu(s) were not found: {', '.join(missing_menus)}")

    # replace name keys with the full config symbol for each key:
    syms = list(config.syms[sym] for sym in sym_names_to_reset if sym not in missing_syms)
    menus = list(config.menu_ids[menu] for menu in menu_ids_to_reset if menu not in missing_menus)

    for sym in syms:
        if kconfiglib._restore_default(sym.nodes[0]):
            log.print(f"Reset {sym.name} to default value", file=sys.stderr, markup=False)
        else:
            error.append(f"Failed to reset {sym.name} to default value")

    for menu in menus:
        if kconfiglib._recursively_perform_action(menu, kconfiglib._restore_default):
            log.print(f"Reset menu {menu.id} to default values", file=sys.stderr, markup=False)
        else:
            error.append(f"Failed to reset menu {menu.id} to default values")


def _is_base_n(i: str, n: int) -> bool:
    try:
        int(i, n)
        return True
    except ValueError:
        return False


def get_active_range(sym: kconfiglib.Symbol) -> Tuple[Optional[Union[int, float]], Optional[Union[int, float]]]:
    """
    Returns a tuple of (low, high) numeric values if a range
    limit is active for this symbol, or (None, None) if no range
    limit exists.
    """
    try:
        for low_expr, high_expr, cond in sym.ranges:
            if kconfiglib.expr_value(cond):
                if sym.orig_type == kconfiglib.FLOAT:
                    low: Union[int, float] = (
                        float(low_expr.str_value) if kconfiglib.is_float(low_expr.str_value) else 0.0
                    )
                    high: Union[int, float] = (
                        float(high_expr.str_value) if kconfiglib.is_float(high_expr.str_value) else 0.0
                    )
                else:
                    type_to_base = kconfiglib._TYPE_TO_BASE
                    base = type_to_base[sym.orig_type] if sym.orig_type in type_to_base else 0
                    low = int(low_expr.str_value, base) if _is_base_n(low_expr.str_value, base) else 0
                    high = int(high_expr.str_value, base) if _is_base_n(high_expr.str_value, base) else 0
                return (low, high)
    except ValueError:
        pass
    return (None, None)


def _parse_set_value(
    sym: kconfiglib.Symbol, val: Any
) -> Tuple[Optional[Union[int, str]], Optional[Union[int, float]], Optional[str]]:
    """
    Parse and validate a JSON value for 'sym' against its Kconfig type.

    Returns (kconfig_value, numeric_value, error_message).
    """
    if sym.type == kconfiglib.BOOL:
        if val is True:
            return 2, None, None
        if val is False:
            return 0, None, None
        return None, None, f"Boolean symbol {sym.name} only accepts true/false values"

    if sym.type == kconfiglib.INT:
        if type(val) is int:
            return str(val), val, None
        if type(val) is str and _is_base_n(val, 10):
            return val, int(val, 10), None
        return None, None, f"Integer symbol {sym.name} requires a valid integer value"

    if sym.type == kconfiglib.HEX:
        try:
            if type(val) is int:
                num_val = val
            elif type(val) is str and "\n" not in val and "\r" not in val:
                num_val = int(val, 16)  # input can be a decimal JSON value or a string of hex digits
            else:
                raise TypeError
        except (ValueError, TypeError):
            return (
                None,
                None,
                f"Hex symbol {sym.name} can accept a decimal integer or a string of hex digits, only",
            )
        if num_val < 0:
            return None, None, f"Hex symbol {sym.name} requires a non-negative value"
        return hex(num_val), num_val, None

    if sym.type == kconfiglib.FLOAT:
        if type(val) is bool or not kconfiglib.is_float(str(val)):
            return None, None, f"Float symbol {sym.name} requires a valid float value"
        # Accept float, int, or string representation of a float
        sval = str(val)
        return sval, float(sval), None

    return str(val), None, None


def handle_set(config, error, to_set):
    missing = [k for k in to_set if k not in config.syms]
    if missing:
        error.append(f"The following config symbol(s) were not found: {', '.join(missing)}")
    # replace name keys with the full config symbol for each key:
    to_set = dict((config.syms[k], v) for (k, v) in to_set.items() if k not in missing)

    # Work through the list of values to set, noting that
    # some may not be immediately applicable (maybe their visibility or
    # active range depends on another value which is being set). Therefore,
    # defer knowing if any value is unsettable until the end.

    while len(to_set):
        set_pass = [(k, v) for (k, v) in to_set.items() if k.visibility]
        if not set_pass:
            break  # no visible keys left
        made_progress = False
        for sym, val in set_pass:
            kconfig_val, num_val, parse_err = _parse_set_value(sym, val)
            if parse_err is not None:
                error.append(parse_err)
                del to_set[sym]
                continue

            if num_val is not None:
                low, high = get_active_range(sym)
                if low is not None and high is not None and not (low <= num_val <= high):
                    continue  # defer: another symbol in to_set may change the active range

            if sym.set_value(kconfig_val):
                log.print(f"Set {sym.name}", file=sys.stderr)
                made_progress = True
            else:
                error.append(f"Invalid value {val!r} for symbol {sym.name}")
            del to_set[sym]

        if not made_progress:
            break

    not_visible = [sym for sym in to_set if not sym.visibility]
    out_of_range = [(sym, val) for sym, val in to_set.items() if sym.visibility]

    if not_visible:
        error.append(
            f"The following config symbol(s) were not visible so were not updated: "
            f"{', '.join(s.name for s in not_visible)}"
        )

    for sym, val in out_of_range:
        low, high = get_active_range(sym)
        if sym.type == kconfiglib.HEX and low is not None and high is not None:
            error.append(
                f"Value {val!r} for symbol {sym.name} is outside the active range [{hex(int(low))}, {hex(int(high))}]"
            )
        else:
            error.append(f"Value {val!r} for symbol {sym.name} is outside the active range [{low}, {high}]")


def diff(before, after):
    """
    Return a dictionary with the difference between 'before' and 'after',
    for items which are present in 'after' dictionary
    """
    diff = dict((k, v) for (k, v) in after.items() if before.get(k, None) != v)
    return diff


def get_ranges(config):
    ranges_dict = {}

    def handle_node(node):
        sym = node.item
        if type(sym) is not kconfiglib.Symbol:
            return
        active_range = get_active_range(sym)
        if active_range[0] is not None:
            ranges_dict[sym.name] = active_range

    for n in config.node_iter():
        handle_node(n)
    return ranges_dict


def get_visible(config):
    """
    Return a dict mapping node IDs (config names or menu node IDs) to True/False for their visibility
    """
    result = {}
    menus = []

    # when walking the menu the first time, only
    # record whether the config symbols are visible
    # and make a list of menu nodes (that are not symbols)
    def handle_node(node):
        sym = node.item
        try:
            visible = sym.visibility != 0
            result[node] = visible
        except AttributeError:
            menus.append(node)

    for n in config.node_iter():
        handle_node(n)

    # now, figure out visibility for each menu. A menu is visible if any of its children are visible
    for m in reversed(menus):  # reverse to start at leaf nodes
        result[m] = any(v for (n, v) in result.items() if n.parent == m)

    # return a dict mapping the node ID to its visibility.
    result = dict((n.id, v) for (n, v) in result.items())

    return result
