import copy
import json
import logging
import os
import sys
import time
from collections.abc import Generator, Mapping
from functools import lru_cache
from glob import glob
from inspect import cleandoc
from pathlib import Path
from textwrap import indent
from typing import Any, Optional

import github
import github.Auth
import github.Organization
import github.Team
import jsonschema
import requests
from conda_build.license_family import allowed_license_families
from conda_build.metadata import (
    ensure_valid_license_family,
)
from rattler_build_conda_compat import loader as rattler_loader
from ruamel.yaml.constructor import DuplicateKeyError

from conda_smithy.configure_feedstock import _read_forge_config
from conda_smithy.deprecations import deprecated
from conda_smithy.linter import conda_recipe_v1_linter
from conda_smithy.linter import messages as msg
from conda_smithy.linter.hints import (
    _hint_abi3_cross_python_run_exports,
    _hint_abi3_missing_abi3audit,
    _hint_check_spdx,
    _hint_dependency_pins,
    _hint_deprecated_environment_variables,
    _hint_legacy_pypi_url,
    _hint_noarch_python_test_latest,
    _hint_noarch_python_use_python_min,
    _hint_os_version,
    _hint_pip_no_build_backend,
    _hint_pip_usage,
    _hint_python_version_independent_test_latest,
    _hint_rattler_build_bld_bat,
    _hint_rattler_build_sp_dir,
    _hint_redundant_python_min,
    _hint_shellcheck_usage,
    _hint_space_separated_specs,
    _hint_suggest_noarch,
)
from conda_smithy.linter.lints import (
    _lint_about_contents,
    _lint_build_section_should_be_before_run,
    _lint_build_section_should_have_a_number,
    _lint_check_usage_of_whls,
    _lint_feedstock_name,
    _lint_feedstock_name_not_end_with_feedstock,
    _lint_floats_quoted,
    _lint_go_licenses_are_bundled,
    _lint_invalid_workflow_settings,
    _lint_jinja_var_references,
    _lint_jinja_variables_definitions,
    _lint_legacy_usage_of_compilers,
    _lint_license_cannot_be_unknown,
    _lint_license_family_should_be_valid,
    _lint_license_should_not_have_license,
    _lint_no_comment_selectors,
    _lint_noarch,
    _lint_noarch_and_runtime_dependencies,
    _lint_non_noarch_builds,
    _lint_osx_pins,
    _lint_package_version,
    _lint_pin_subpackages,
    _lint_recipe_have_tests,
    _lint_recipe_is_abi3_bool,
    _lint_recipe_is_parsable,
    _lint_recipe_maintainers,
    _lint_recipe_v1_noarch_and_runtime_dependencies,
    _lint_require_lower_bound_on_python_version,
    _lint_rust_licenses_are_bundled,
    _lint_section_order,
    _lint_selectors_should_be_in_tidy_form,
    _lint_should_be_empty_line,
    _lint_single_space_in_pinned_requirements,
    _lint_sources_should_have_hash,
    _lint_stdlib,
    _lint_subheaders,
    _lint_usage_of_legacy_patterns,
    _lint_v1_malformed_sections,
)
from conda_smithy.linter.messages.base import LinterMessage
from conda_smithy.linter.utils import (
    CONDA_BUILD_TOOL,
    EXPECTED_SECTION_ORDER,
    RATTLER_BUILD_TOOL,
    _get_all_test_requirements,
    _get_section,
    _lint_recipe_name_str,
    find_local_config_file,
    flatten_v1_if_else,
    load_linter_toml_metadata,
    split_lints_hints,
)
from conda_smithy.utils import get_yaml, render_meta_yaml
from conda_smithy.validate_schema import validate_json_schema
from conda_smithy.linter.lint_file import LintFileSection, LintFile, LintFileList

from .lint_recipe import (
    _format_validation_msg,
    find_recipe_directory,
    lintify_forge_yaml
)

NEEDED_FAMILIES = ["gpl", "bsd", "mit", "apache", "psf"]

LOGGER = logging.getLogger(__name__)

#: HTTP statuses that indicate a transient failure (rate limit / server error)
#: rather than a definitive answer about whether a maintainer exists.
_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})


def _get_feedstock_config(recipe_dir: Optional[str] = None) -> dict:
    feedstock_config_keys = {}
    if recipe_dir:
        feedstock_config_file = find_local_config_file(recipe_dir, "conda-forge.yml")
        if feedstock_config_file:
            with open(feedstock_config_file, encoding="utf-8") as fh:
                feedstock_config_keys = get_yaml().load(fh)

    return feedstock_config_keys


def _get_recipe_config_keys(recipe_dir: Optional[str] = None) -> dict:
    """
    This function maps the two different recipe config formats to their keys

    Currently, the content of variant.yaml files is not validated; the only
    relevant information in that case is whether the file has been found
    (i.e. the entry of the dict for "variant.yaml" is not None).
    """
    # mapping from possible filenames to their content; v1 recipes can use either format
    recipe_config_keys = {"conda_build_config.yaml": None, "variants.yaml": None}
    if recipe_dir:
        for config_filename in recipe_config_keys.copy().keys():
            config_file = find_local_config_file(recipe_dir, config_filename)
            if not config_file:
                # file not found, leave as None
                continue
            # otherwise, the file exists; content is definitely not None
            recipe_config_keys[config_filename] = {}
            # the linter currently does not analyze content of variants.yaml directly
            if config_filename == "conda_build_config.yaml":
                with open(config_file, encoding="utf-8") as fh:
                    fh_data = fh.read()
                    if fh_data:
                        recipe_config_keys[config_filename] = set(
                            get_yaml().load(fh_data).keys()
                        )

    return recipe_config_keys


def lint_recipe_section():
    pass


def lint_recipe(
    lint_file: LintFile,
    conda_forge: bool = False,
    recipe_version: int = 0,
) -> Generator[LinterMessage]:
    # Walk thru each section and apply appropriate lints
    pass

def main(recipe_dir, conda_forge=False, return_hints=False, feedstock_dir=None):
    recipe_dir, build_tool = find_recipe_directory(recipe_dir, feedstock_dir)

    if build_tool == RATTLER_BUILD_TOOL:
        recipe_file = os.path.join(recipe_dir, "recipe.yaml")
    else:
        recipe_file = os.path.join(recipe_dir, "meta.yaml")

    if not os.path.exists(recipe_file):
        raise OSError(f"No recipe file found in {recipe_dir}")

    # TODO: convert lintify forge_yaml to use line numbering scheme
    # this call to lint the confa-forge.yml has to come before the
    # actual recipe linter is called
    # rattler-build-conda-compat
    # is setting a global option to force yaml to be parsed as a string
    # see https://github.com/prefix-dev/rattler-build-conda-compat/issues/88
    validation_errors, validation_hints = lintify_forge_yaml(recipe_dir=recipe_dir)

    recipe_dir = os.path.dirname(lint_file)
    recipe_fname_v0 = os.path.join(recipe_dir, "meta.yaml")
    recipe_fname_v1 = os.path.join(recipe_dir, "recipe.yaml")

    if os.path.exists(recipe_fname_v0) and os.path.exists(recipe_fname_v1):
        validation_errors = msg.r.DuplicateRecipes()
    else:    
        lint_file = LintFile(recipe_file)
        recipe_version = 1 if build_tool == RATTLER_BUILD_TOOL else 0
        # irrespective of the expected recipe_version, lint if both recipe types are present
        lints, hints = split_lints_hints(
            lint_recipe(lint_file, conda_forge, recipe_version=recipe_version)
        )
    
    results = [x.as_string() for x in lints]
    results.extend([_format_validation_msg(err) for err in validation_errors])

    if return_hints:
        hint_strings = [x.as_string() for x in hints]
        hint_strings.extend(validation_hints)
        return results, hint_strings
    else:
        return results


if __name__ == "__main__":
    # This block is supposed to help debug how the rendered version
    # of the linter bot would look like in Github. Taken from
    # https://github.com/conda-forge/conda-forge-webservices/blob/747f75659/conda_forge_webservices/linting.py#L138C1-L146C72
    rel_path = sys.argv[1]
    lints, hints = main(rel_path, False, True)
    messages = []
    if lints:
        all_pass = False
        messages.append(
            "\nFor **{}**:\n\n{}".format(
                rel_path, "\n".join(f"* ❌ {lint}" for lint in lints)
            )
        )
    if hints:
        messages.append(
            "\nFor **{}**:\n\n{}".format(
                rel_path, "\n".join(f"* ℹ️ {hint}" for hint in hints)
            )
        )

    print(*messages, sep="\n")
