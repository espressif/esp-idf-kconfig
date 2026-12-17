#!/usr/bin/env python
#
# Command line tool to take in ESP-IDF sdkconfig files with project
# settings and output data in multiple formats (update config, generate
# header file, generate .cmake include file, documentation, etc).
#
# Used internally by the ESP-IDF build system. But designed to be
# non-IDF-specific.
#
# SPDX-FileCopyrightText: 2018-2026 Espressif Systems (Shanghai) CO LTD
# SPDX-License-Identifier: Apache-2.0
import json
import os.path
import sys
import tempfile
import textwrap
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import Union

import rich_click as click
from esp_pylib.excepthook import install_exception_reporting
from esp_pylib.logger import log
from rich.markup import escape

import esp_idf_kconfig.gen_kconfig_doc as gen_kconfig_doc
import esp_kconfiglib.core as kconfiglib
from esp_idf_kconfig import __version__
from esp_kconfiglib.constants import build_idf_min_config_header
from esp_kconfiglib.constants import build_idf_sdkconfig_header
from esp_kconfiglib.deprecated import DeprecatedOptions
from esp_kconfiglib.deprecated import load_rename_files_from_env
from esp_kconfiglib.kconfig_grammar import KconfigParseError
from esp_kconfiglib.legacy_constructs import find_legacy_constructs

_PARSER_DIAG_EXCEPTIONS = (kconfiglib.KconfigError, KconfigParseError)


def _v1_accepts(kconfig: str) -> bool:
    try:
        kconfiglib.Kconfig(kconfig, parser_version=1, print_report=False)
    except _PARSER_DIAG_EXCEPTIONS:
        return False
    except Exception:
        return False
    return True


def _diagnose_v2_parse_failure(exc: BaseException, kconfig: str) -> None:
    """
    Try to find out why parser v2 failed.

    v1 accepts
    -> check for legacy constructs near the error (find_legacy_constructs()):
        * legacy/known unsupported constructs found
          -> intended failure, log.die() with explanation and temporary workaround
        * no legacy constructs found
          -> probably genuine v2 bug, do not diagnose further
    v1 rejects -> probably genuine Kconfig file error, do not diagnose further
    """
    if not _v1_accepts(kconfig):
        # Both parsers reject the tree — let the caller handle that.
        return

    filename = getattr(exc, "file", None)
    linenum = getattr(exc, "line", None)
    if filename and linenum:
        matches = find_legacy_constructs(filename, linenum, os.path.join(os.getenv("srctree", ""), kconfig))
    else:
        matches = []

    if matches:
        details = "\n".join(
            f"  {escape(str(getattr(exc, 'file', kconfig)))}:{match.line_nr}: {match.description}" for match in matches
        )
        log.die(
            f"{escape(str(exc))}\n\n"
            "This parse failure is intended: parser v2 does not support the "
            "following Kconfig legacy constructs near the error location:\n"
            f"{details}\n"
            "Temporary workaround: export KCONFIG_PARSER_VERSION=1 and retry."
        )

    log.die(
        f"{escape(str(exc))}\n\n"
        "This Kconfig tree parses successfully with the legacy parser (v1) "
        "but fails with the new parser (v2). This may indicate a parser bug.\n"
        "Workaround: export KCONFIG_PARSER_VERSION=1 and retry."
    )


def write_config(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write symbol values in sdkconfig format, optionally with deprecated compatibility block."""
    config.write_config(filename, header=build_idf_sdkconfig_header(), write_deprecated=write_deprecated)


def write_min_config(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """
    Write a minimal (savedefconfig) configuration file.

    Builds the ESP-IDF header and delegates to
    :meth:`Kconfig.write_min_config`.
    """
    header = build_idf_min_config_header(config)
    use_labels = os.environ.get("ESP_IDF_KCONFIG_MIN_LABELS", "") == "1"
    config.write_min_config(filename, header=header, labels=use_labels, normalize_unset=True)


def write_header(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write symbol values as a C header file, optionally with deprecated #define aliases."""
    idf_version = os.environ.get("IDF_VERSION", "")
    CONFIG_HEADING = f"""/*
 * Automatically generated file. DO NOT EDIT.
 * Espressif IoT Development Framework (ESP-IDF) {idf_version} Configuration Header
 */
#pragma once
"""
    config.write_autoconf(filename, header=CONFIG_HEADING, write_deprecated=write_deprecated)


def write_cmake(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write symbol values as a CMake include file, optionally with deprecated variables."""
    deprecated_options = config.deprecated_options

    with open(filename, "w", encoding=config._encoding) as f:
        tmp_dep_list = []
        prefix = config.config_prefix

        f.write(
            textwrap.dedent(
                """\
                #
                # Automatically generated file. DO NOT EDIT.
                # Espressif IoT Development Framework (ESP-IDF) Configuration cmake include file
                #
                """
            )
        )

        configs_list = list()
        # Symbols defined in multiple locations share a single Symbol object;
        # visit each of them once so set() lines and CONFIGS_LIST entries
        # are not duplicated.
        seen_syms = set()

        def write_node(node: kconfiglib.MenuNode) -> None:
            sym = node.item
            if not isinstance(sym, kconfiglib.Symbol):
                return

            if sym.config_string:
                val = sym.str_value
                if sym.orig_type == kconfiglib.BOOL and val == "n":
                    val = ""
                elif sym.orig_type == kconfiglib.STRING:
                    val = kconfiglib._escape(val)
                elif sym.orig_type == kconfiglib.HEX:
                    val = hex(int(val, 16))
                f.write(f'set({prefix}{sym.name} "{val}")\n')

                configs_list.append(prefix + sym.name)
                if write_deprecated and deprecated_options:
                    dep_opts = deprecated_options.get_deprecated_option(sym.name)
                    for opt in dep_opts:
                        if deprecated_options.is_inversion(opt) and sym.orig_type == kconfiglib.BOOL:
                            val = "y" if not val else ""
                        tmp_dep_list.append('set({}{} "{}")\n'.format(prefix, opt, val))
                        configs_list.append(prefix + opt)

        for n in config.node_iter():
            if n.item not in seen_syms:
                seen_syms.add(n.item)
                write_node(n)
        f.write("set(CONFIGS_LIST {})".format(";".join(configs_list)))

        if len(tmp_dep_list) > 0:
            f.write("\n# List of deprecated options for backward compatibility\n")
            f.writelines(tmp_dep_list)


def get_json_values(config: kconfiglib.Kconfig) -> dict:
    """Extract symbol values as a Python dict with typed values."""
    config_dict = {}

    def write_node(node: kconfiglib.MenuNode) -> None:
        sym = node.item
        if not isinstance(sym, kconfiglib.Symbol):
            return

        if sym.config_string:
            candidate_val: str = sym.str_value
            if not candidate_val and sym.type in (
                kconfiglib.INT,
                kconfiglib.HEX,
                kconfiglib.FLOAT,
            ):
                log.warn(
                    f"{sym.name} has no value set in the configuration."
                    " This can be caused e.g. by missing default value for the current chip version."
                )
                val: Optional[Union[str, bool, int, float]] = None
            elif sym.type == kconfiglib.BOOL:
                val = candidate_val != "n"
            elif sym.type == kconfiglib.HEX:
                val = int(candidate_val, 16)
            elif sym.type == kconfiglib.INT:
                val = int(candidate_val)
            elif sym.type == kconfiglib.FLOAT:
                val = float(candidate_val)
            else:
                val = candidate_val
            config_dict[sym.name] = val

    for n in config.node_iter(False):
        write_node(n)
    return config_dict


def write_json(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write symbol values as a JSON file."""
    config_dict = get_json_values(config)
    with open(filename, "w", encoding=config._encoding) as f:
        json.dump(config_dict, f, indent=4, sort_keys=True)


def write_json_menus(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write the full menu tree structure as a JSON file."""
    existing_ids: Set[str] = set()
    result: List = []
    node_lookup: Dict = {}

    def _parse_range_bound(
        bound: kconfiglib.Symbol,
        sym: kconfiglib.Symbol,
        node: kconfiglib.MenuNode,
    ) -> Union[int, float]:
        if sym.type == kconfiglib.FLOAT:
            try:
                return float(bound.str_value)
            except ValueError:
                log.warn(
                    f"{escape(node.filename)}:{node.linenr}: range bound {escape(bound.name)} "
                    f"on {escape(sym.name)} has invalid float value '{escape(bound.str_value)}', using 0.0"
                )
                return 0.0

        base = 16 if sym.type == kconfiglib.HEX else 10
        try:
            return int(bound.str_value, base)
        except ValueError:
            log.warn(
                f"{escape(node.filename)}:{node.linenr}: range bound {escape(bound.name)} "
                f"on {escape(sym.name)} has invalid base-{base} value '{escape(bound.str_value)}', using 0"
            )
            return 0

    def write_node(node: kconfiglib.MenuNode) -> None:
        try:
            json_parent = node_lookup[node.parent]["children"]
        except KeyError:
            assert node.parent not in node_lookup
            json_parent = result

        if node.dep is node.kconfig.y:
            depends = None
        else:
            depends = kconfiglib.expr_str(node.dep)

        try:
            is_menuconfig = node.is_menuconfig and isinstance(node.item, kconfiglib.Symbol)
        except AttributeError:
            is_menuconfig = False

        new_json: Dict[str, Any] = {}
        if node.item == kconfiglib.MENU or is_menuconfig:
            new_json = {
                "type": "menu",
                "title": node.prompt[0] if node.prompt else "",
                "depends_on": depends,
                "children": [],
            }
            if is_menuconfig and isinstance(node.item, kconfiglib.Symbol):
                sym = node.item
                new_json["name"] = sym.name
                new_json["help"] = node.help
                new_json["is_menuconfig"] = is_menuconfig
                greatest_range = None
                if isinstance(sym, (kconfiglib.Symbol, kconfiglib.MenuNode)) and len(sym.ranges) > 0:
                    for min_range, max_range, cond_expr in sym.ranges:
                        if kconfiglib.expr_value(cond_expr):
                            greatest_range = [min_range, max_range]
                new_json["range"] = greatest_range

        elif isinstance(node.item, kconfiglib.Symbol):
            sym = node.item
            greatest_range = None
            if len(sym.ranges) > 0:
                for min_range, max_range, cond_expr in sym.ranges:
                    if kconfiglib.expr_value(cond_expr):
                        greatest_range = [
                            _parse_range_bound(min_range, sym, node),
                            _parse_range_bound(max_range, sym, node),
                        ]
                        break

            new_json = {
                "type": kconfiglib.TYPE_TO_STR[sym.type],
                "name": sym.name,
                "title": node.prompt[0] if node.prompt else None,
                "depends_on": depends,
                "help": node.help,
                "range": greatest_range,
                "children": [],
            }
        elif isinstance(node.item, kconfiglib.Choice):
            choice = node.item
            new_json = {
                "type": "choice",
                "title": node.prompt[0] if node.prompt else "",
                "name": choice.name,
                "depends_on": depends,
                "help": node.help,
                "children": [],
            }

        if new_json:
            if node.id in existing_ids:
                raise RuntimeError(
                    "Config file contains two items with the same id: "
                    f" {node.id} ({node.prompt[0] if node.prompt else ''}). "
                    "Please rename one of these items to avoid ambiguity."
                )
            new_json["id"] = node.id

            json_parent.append(new_json)
            node_lookup[node] = new_json

    for n in config.node_iter():
        write_node(n)
    with open(filename, "w", encoding=config._encoding) as f:
        f.write(json.dumps(result, sort_keys=True, indent=4))


def append_deprecated_doc(
    deprecated_options: DeprecatedOptions,
    config: kconfiglib.Kconfig,
    visibility: gen_kconfig_doc.ConfigTargetVisibility,
    path_output: str,
) -> None:
    """Append deprecated options documentation section to an RST docs file."""

    def option_was_written(opt: str) -> bool:
        if opt in config.named_choices:
            syms = config.named_choices[opt].syms
            for s in syms:
                if any(visibility.visible(node) for node in s.nodes):
                    return True
            return False
        else:
            try:
                return any(visibility.visible(node) for node in config.syms[opt].nodes)
            except KeyError:
                return False

    if deprecated_options.has_entries:
        with open(path_output, "a", encoding=deprecated_options.encoding) as f_o:
            header = "Deprecated options and their replacements"
            f_o.write(".. _configuration-deprecated-options:\n\n{}\n{}\n\n".format(header, "-" * len(header)))
            for dep_opt in sorted(deprecated_options.r_dic):
                new_opt = deprecated_options.r_dic[dep_opt]
                if option_was_written(new_opt) and (new_opt not in config.syms or config.syms[new_opt].choice is None):
                    f_o.write(
                        "- {}{} ({}:ref:`{}{}`)\n".format(
                            config.config_prefix,
                            dep_opt,
                            "inversion of " if dep_opt in deprecated_options.inversions else "",
                            config.config_prefix,
                            new_opt,
                        )
                    )

                    if new_opt in config.named_choices:
                        syms = config.named_choices[new_opt].syms
                        for sym in syms:
                            if sym.name in deprecated_options.rev_r_dic:
                                dep_names = deprecated_options.rev_r_dic[sym.name]
                                dep_names = [config.config_prefix + name for name in dep_names]
                                f_o.write("    - {}\n".format(", ".join(dep_names)))


def write_docs(kconfig: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write Kconfig documentation in RST format, optionally with deprecated options section."""
    try:
        target = os.environ["IDF_TARGET"]
    except KeyError:
        log.die("IDF_TARGET environment variable must be defined!")

    visibility = gen_kconfig_doc.ConfigTargetVisibility(kconfig, target)
    gen_kconfig_doc.write_docs(kconfig, visibility, filename)
    if write_deprecated and kconfig.deprecated_options:
        append_deprecated_doc(kconfig.deprecated_options, kconfig, visibility, filename)


def write_report(config: kconfiglib.Kconfig, filename: str, write_deprecated: bool = True) -> None:
    """Write the Kconfig parse report to a JSON file."""
    config.report.output_json(filename)


def write_cdep_tree(config: kconfiglib.Kconfig, path: str, write_deprecated: bool = True) -> None:
    """Write the cdep_tree file structure for incremental rebuild tracking.

    Creates e.g. path/feature/enable.cdep for FEATURE_ENABLE.
    When deprecated options are loaded, also touches cdep files for deprecated aliases.
    """
    config.sync_deps(path)


def update_if_changed(source: str, destination: str, encoding: str) -> None:
    """Copy source to destination only if the content differs."""
    with open(source, "r", encoding=encoding) as f:
        source_contents = f.read()

    if os.path.exists(destination):
        with open(destination, "r", encoding=encoding) as f:
            dest_contents = f.read()
        if source_contents == dest_contents:
            return

    with open(destination, "w", encoding=encoding) as f:
        f.write(source_contents)


OUTPUT_FORMATS = {
    "config": write_config,
    "header": write_header,
    "cmake": write_cmake,
    "docs": write_docs,
    "json": write_json,
    "json_menus": write_json_menus,
    "savedefconfig": write_min_config,
    "report": write_report,
    "cdep_tree": write_cdep_tree,
}


@click.command(
    help=f"kconfgen v{__version__} - Config Generation Tool",
    context_settings=dict(help_option_names=["-h", "--help"]),
)
@click.option(
    "--config",
    "sdkconfig_file",
    default=None,
    help="Project configuration settings",
)
@click.option(
    "--defaults",
    multiple=True,
    help="Optional project defaults file, used if --config file doesn't exist. "
    "Multiple files can be specified using multiple --defaults arguments.",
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
    "--dont-write-deprecated",
    is_flag=True,
    default=False,
    help="Do not write compatibility statements for deprecated values",
)
@click.option(
    "--menuconfig",
    is_flag=True,
    default=False,
    help="Launch interactive menuconfig before generating output files",
)
@click.option(
    "--output",
    nargs=2,
    multiple=True,
    type=(str, str),
    metavar="FORMAT FILENAME",
    help="Write output file (format and output filename)",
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
    "--list-separator",
    type=click.Choice(["space", "semicolon"]),
    default="space",
    help="Separator used in environment list variables (COMPONENT_SDKCONFIG_RENAMES)",
)
def main(
    sdkconfig_file,
    defaults,
    kconfig,
    sdkconfig_rename,
    dont_write_deprecated,
    menuconfig,
    output,
    env,
    env_file,
    list_separator,
):
    install_exception_reporting()

    for fmt, _ in output:
        if fmt not in OUTPUT_FORMATS.keys():
            log.die(f"Format '{escape(fmt)}' not recognized. Known formats: {escape(str(list(OUTPUT_FORMATS.keys())))}")

    try:
        env_pairs = [(name, value) for (name, value) in (e.split("=", 1) for e in env)]
    except ValueError:
        log.die("--env arguments must each contain =. To unset an environment variable, use 'ENV='")

    for name, value in env_pairs:
        os.environ[name] = value

    if env_file is not None:
        env_vars = json.load(env_file)
        os.environ.update(env_vars)
    parser_version = kconfiglib.select_parser_version(kconfig)
    # TODO Once ESP-IDF will fully support kconfig report, we should switch to "quiet" as default
    #      to avoid printing the report several times during the build.
    print_report = os.environ.get("KCONFIG_REPORT_VERBOSITY", "default") != "quiet"
    try:
        config = kconfiglib.Kconfig(
            kconfig,
            parser_version=parser_version,
            print_report=(
                print_report
                and not (sdkconfig_file and os.path.exists(sdkconfig_file))  # report after sdkconfig loaded (if any)
                and len(defaults) == 0  # if defaults are loaded, report will be printed after that
            ),
        )
    except _PARSER_DIAG_EXCEPTIONS as e:
        if parser_version == 2:
            _diagnose_v2_parse_failure(e, kconfig)
        raise
    kconfig_encoding = config._encoding

    load_rename_files_from_env(
        config,
        sdkconfig_rename=sdkconfig_rename,
        list_separator=list_separator,
    )

    if len(defaults) > 0:

        def _replace_empty_assignments(path_in, path_out):  # empty assignment: CONFIG_FOO=
            with open(path_in, "r", encoding=kconfig_encoding) as f_in, open(
                path_out, "w", encoding=kconfig_encoding
            ) as f_out:
                for line_num, line in enumerate(f_in, start=1):
                    line = line.strip()
                    if line.endswith("="):
                        line += "n"
                        log.note(f"{escape(path_out)}:{line_num} line was updated to {line}")
                    f_out.write(line)
                    f_out.write("\n")

        for name in defaults:
            log.print(f"Loading defaults file {escape(name)}...", file=sys.stderr, markup=False)
            if not os.path.exists(name):
                raise RuntimeError(f"Defaults file not found: {name}")
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="kconfgen_tmp", mode="w+", delete=False, encoding=kconfig_encoding
                ) as f:
                    temp_file = f.name
                _replace_empty_assignments(name, temp_file)
                config.load_config(temp_file, replace=False)

                for symbol, value in config.missing_syms:
                    log.note(f"unknown kconfig symbol '{escape(symbol)}' assigned to '{escape(str(value))}' in {name}")
            finally:
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
        if print_report and not (sdkconfig_file and os.path.exists(sdkconfig_file)):
            config.report.print_report()

    if sdkconfig_file and os.path.exists(sdkconfig_file):
        config.load_config(sdkconfig_file, replace=False, print_report=print_report)

    if menuconfig:
        # Local import keeps non-interactive kconfgen runs free of textual.
        from esp_menuconfig import menuconfig as run_menuconfig

        needs_save = run_menuconfig(config)
        if not needs_save:
            # The user exited menuconfig without saving: nothing to do.
            return

        # Edge case: save, then edit more, then discard. run_menuconfig returns
        # True, but three states exist:
        # 1. config (Kconfig object) — still holds the discarded later edits
        # 2. sdkconfig — last saved state (correct)
        # 3. other files (.h, .cmake, ...) — pre-menuconfig state
        # Reload sdkconfig so discarded edits are dropped before regenerating
        # the other outputs.
        if sdkconfig_file and os.path.exists(sdkconfig_file):
            config.load_config(sdkconfig_file, replace=True, print_report=False)

    write_deprecated = not dont_write_deprecated

    for output_type, filename_or_path in output:
        if output_type == "cdep_tree":
            write_cdep_tree(config, filename_or_path)
            continue
        with tempfile.NamedTemporaryFile(
            prefix="kconfgen_tmp",
            mode="w+",
            delete=False,
            encoding=kconfig_encoding,
        ) as f:
            temp_file = f.name
        try:
            output_function = OUTPUT_FORMATS[output_type]
            output_function(config, temp_file, write_deprecated=write_deprecated)
            update_if_changed(temp_file, filename_or_path, encoding=kconfig_encoding)
        finally:
            try:
                os.remove(temp_file)
            except OSError:
                pass
