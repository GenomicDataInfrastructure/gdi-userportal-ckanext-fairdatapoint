# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: AGPL-3.0-only
"""
The languages a harvested label is kept in.

English and Dutch always, plus every language the dataset schema offers in its form
(``form_languages``): the languages the catalogue answers in, so a label the source has in
one of them is stored. It is read from the schema scheming serves, so no setting of this
extension is needed, and a deployment without scheming (or a schema that cannot be read)
keeps English and Dutch.
"""
from __future__ import annotations

import logging

from ckan.plugins import toolkit

log = logging.getLogger(__name__)

DEFAULT_LANGUAGES = ("en", "nl")
DATASET_TYPE = "dataset"


def language_code(value) -> str:
    """The primary subtag of a language code, lower case: ``nl_NL`` and ``NL`` give ``nl``."""
    if not isinstance(value, str):
        return ""
    return value.strip().replace("_", "-").split("-", 1)[0].lower()


def resolve_languages() -> tuple[str, ...]:
    """The language codes to resolve labels in: English, Dutch and the form languages of the schema."""
    try:
        action = toolkit.get_action("scheming_dataset_schema_show")
    except Exception as error:  # not registered (no scheming), or no CKAN application to ask: the defaults are right
        log.debug("Cannot ask for the form languages of the dataset schema: %s", error)
        action = None
    form_languages = None
    if action is not None:
        try:
            schema = action({}, {"type": DATASET_TYPE})
            form_languages = schema.get("form_languages") if isinstance(schema, dict) else None
        except toolkit.ObjectNotFound:  # no schema of this type: the defaults are right
            pass
        except Exception as error:
            # A schema that is there but cannot be read (a database error, a broken schema) shrinks the
            # languages to the defaults: labels in the form languages are not stored, and that is said.
            log.warning(
                "Could not read the form languages of the dataset schema, using %s: %s",
                ", ".join(DEFAULT_LANGUAGES),
                error,
            )

    extra = [language_code(code) for code in form_languages] if isinstance(form_languages, (list, tuple)) else []
    return tuple(dict.fromkeys([*DEFAULT_LANGUAGES, *(code for code in extra if code)]))
