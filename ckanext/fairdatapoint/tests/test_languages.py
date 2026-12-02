# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: AGPL-3.0-only
import logging
from unittest.mock import patch

import pytest
from ckan.plugins import toolkit

from ckanext.fairdatapoint.languages import resolve_languages


def _schema(schema):
    return patch("ckanext.fairdatapoint.languages.toolkit.get_action", return_value=lambda context, data: schema)


@pytest.mark.parametrize(
    ["schema", "expected"],
    [
        ({"form_languages": ["en"]}, ("en", "nl")),
        ({"form_languages": ["en", "nl"]}, ("en", "nl")),
        ({"form_languages": ["en", "de"]}, ("en", "nl", "de")),
        ({"form_languages": ["nl_NL", "FR", " de-AT "]}, ("en", "nl", "fr", "de")),
        # two regions of one language are one language
        ({"form_languages": ["pt-BR", "pt-PT"]}, ("en", "nl", "pt")),
        ({"form_languages": ["", None, 5]}, ("en", "nl")),
        ({}, ("en", "nl")),
        ({"form_languages": "de"}, ("en", "nl")),
        (None, ("en", "nl")),
    ],
)
def test_the_languages_are_english_dutch_and_the_form_languages_of_the_schema(schema, expected):
    with _schema(schema):
        assert resolve_languages() == expected


@pytest.mark.parametrize("error", [KeyError("no such action"), RuntimeError("no app"), Exception("anything")])
def test_an_action_that_cannot_be_asked_keeps_english_and_dutch(error, caplog):
    # scheming is not installed, or there is no CKAN application: nothing to say about that
    with patch("ckanext.fairdatapoint.languages.toolkit.get_action", side_effect=error), caplog.at_level(
        logging.INFO, logger="ckanext.fairdatapoint.languages"
    ):
        assert resolve_languages() == ("en", "nl")

    assert caplog.records == []


def test_a_schema_that_does_not_exist_keeps_english_and_dutch_quietly(caplog):
    def no_such_schema(context, data):
        raise toolkit.ObjectNotFound("Unknown dataset schema")

    with patch("ckanext.fairdatapoint.languages.toolkit.get_action", return_value=no_such_schema), caplog.at_level(
        logging.INFO, logger="ckanext.fairdatapoint.languages"
    ):
        assert resolve_languages() == ("en", "nl")

    assert caplog.records == []


@pytest.mark.parametrize("error", [RuntimeError("the database is gone"), ValueError("a broken schema")])
def test_a_schema_that_cannot_be_read_keeps_english_and_dutch_and_says_so(error, caplog):
    def broken(context, data):
        raise error

    with patch("ckanext.fairdatapoint.languages.toolkit.get_action", return_value=broken), caplog.at_level(
        logging.INFO, logger="ckanext.fairdatapoint.languages"
    ):
        assert resolve_languages() == ("en", "nl")

    # a failure of the schema action is not the same as a deployment without a schema: labels in the form
    # languages are lost, and the operator reads why
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (
            logging.WARNING,
            "Could not read the form languages of the dataset schema, using en, nl: %s" % error,
        )
    ]


@pytest.mark.ckan_config("ckan.plugins", "scheming_datasets")
@pytest.mark.ckan_config("scheming.dataset_schemas", "ckanext.fairdatapoint:tests/test_data/scheming/schemas/form_languages.yaml")
@pytest.mark.ckan_config("scheming.presets", "ckanext.scheming:presets.json")
@pytest.mark.usefixtures("with_plugins")
def test_the_form_languages_of_the_schema_scheming_serves_are_read():
    # Not mocked: the action of scheming answers with the schema a deployment configures
    assert resolve_languages() == ("en", "nl", "de")


def test_the_dataset_schema_is_asked_for():
    asked = []

    def action(context, data):
        asked.append(data)
        return {"form_languages": ["en"]}

    with patch("ckanext.fairdatapoint.languages.toolkit.get_action", return_value=action) as get_action:
        resolve_languages()

    get_action.assert_called_once_with("scheming_dataset_schema_show")
    assert asked == [{"type": "dataset"}]
