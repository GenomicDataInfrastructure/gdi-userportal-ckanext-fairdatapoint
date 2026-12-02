# SPDX-FileCopyrightText: 2024 Stichting Health-RI
#
# SPDX-License-Identifier: AGPL-3.0-only
from pathlib import Path
from unittest.mock import patch

import pytest
from rdflib import URIRef

from ckanext.fairdatapoint import labels, run_scope
from ckanext.fairdatapoint.run_scope import start_run
from ckanext.fairdatapoint.labels import (
    _collect_values_for_field,
    _is_absolute_uri,
    get_list_unresolved_terms,
    get_missing_languages,
    resolve_labels,
    terms_in_package_dict,
)

TEST_DATA_DIRECTORY = Path(Path(__file__).parent.resolve(), "test_data")


@pytest.fixture
def field_lists():
    """The terms of a dataset from the field lists of this extension: the tests that use it are about what is
    done with the terms, and count the calls of the mocked actions (the schema is asked through one too)."""
    with patch("ckanext.fairdatapoint.labels._terms_from_schema", return_value=None), patch(
        "ckanext.fairdatapoint.labels.resolve_languages", return_value=("en", "nl")
    ):
        yield



@pytest.mark.parametrize(
    ["uri", "resolvable"],
    [
        # Regular resolvable URI
        ("http://www.wikidata.org/entity/Q1568346", True),
        # HTTPS uri
        ("https://example.com/example#uri", True),
        # No path
        ("http://example.com", False),
        # Not a URI at all
        ("appelflap", False),
        # Wrong protocol
        ("ftp://ftp.mozilla.org/robots.txt", False),
        # Empty value
        (None, False),
        # Wrong type
        (12123, False),
    ],
)
def test_absolute_uri(uri, resolvable):
    assert _is_absolute_uri(uri) == resolvable


@pytest.mark.usefixtures("field_lists")  # else it follows the dataset schema of the deployment it runs in
def test_terms_in_package_dict():
    reference_package_dict = {
        "access_rights": [
            "open_access",
            "https://creativecommons.org/publicdomain/zero/1.0/",
        ],
        "theme": "http://publications.europa.eu/resource/authority/data-theme/HEAL",
        "language": [
            "http://id.loc.gov/vocabulary/iso639-1/en",
            "http://id.loc.gov/vocabulary/iso639-1/nl",
        ],
        "has_version": "0.0.1",
    }
    reference_uris = {
        "https://creativecommons.org/publicdomain/zero/1.0/",
        "http://publications.europa.eu/resource/authority/data-theme/HEAL",
        "http://id.loc.gov/vocabulary/iso639-1/en",
        "http://id.loc.gov/vocabulary/iso639-1/nl",
    }

    assert set(terms_in_package_dict(reference_package_dict)) == reference_uris


class TestTermUpdates:

    URI_EN_ONLY = "http://example.com/uri1"
    URI_UNKNOWN = "http://example.com/uri2"
    URI_COMPLETE = "http://example.com/uri3"

    KNOWN_DATA = [
        {"term": URI_EN_ONLY, "term_translation": "moo", "lang_code": "en"},
        {"term": "http://example.com/uri3", "term_translation": "cow", "lang_code": "en"},
        {"term": "http://example.com/uri3", "term_translation": "koe", "lang_code": "nl"},
    ]

    @patch("ckanext.fairdatapoint.labels.resolve_languages", return_value=("en", "nl"))
    @patch("ckan.plugins.toolkit.get_action")
    def test_a_term_missing_one_language_is_unresolved(self, get_action, _languages):
        get_action.return_value.return_value = self.KNOWN_DATA

        out_list = get_list_unresolved_terms(
            [self.URI_EN_ONLY, self.URI_UNKNOWN, self.URI_COMPLETE]
        )

        # the languages are not read through an action here, so the one action asked for is the one of the terms
        get_action.assert_called_once_with("term_translation_show")
        get_action.return_value.assert_called_once()
        assert sorted(out_list) == sorted([self.URI_EN_ONLY, self.URI_UNKNOWN])

    @patch("ckanext.fairdatapoint.labels.resolve_languages", return_value=("en", "nl", "de"))
    @patch("ckan.plugins.toolkit.get_action")
    def test_a_form_language_of_the_schema_is_resolved_too(self, get_action, _languages):
        get_action.return_value.return_value = self.KNOWN_DATA

        missing = get_missing_languages([self.URI_COMPLETE])

        assert missing == {self.URI_COMPLETE: {"de"}}
        asked = get_action.return_value.call_args.args[1]
        assert sorted(asked["lang_codes"]) == ["de", "en", "nl"]

    @patch("ckan.plugins.toolkit.get_action")
    def test_missing_languages_are_reported_per_term(self, get_action):
        get_action.return_value.return_value = self.KNOWN_DATA

        missing = get_missing_languages(
            [self.URI_EN_ONLY, self.URI_UNKNOWN, self.URI_COMPLETE]
        )

        assert missing == {self.URI_EN_ONLY: {"nl"}, self.URI_UNKNOWN: {"en", "nl"}}

    @patch("ckan.plugins.toolkit.get_action")
    def test_only_the_requested_languages_count(self, get_action):
        get_action.return_value.return_value = self.KNOWN_DATA

        assert get_missing_languages([self.URI_EN_ONLY], languages=["en"]) == {}


@pytest.mark.usefixtures("field_lists")
@patch("ckanext.fairdatapoint.labels.get_missing_languages")
@patch(
    "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
)
@patch("ckan.plugins.toolkit.get_action")
def test_resolve_label_happy_flow(
    get_action,
    load_and_translate_uri,
    get_missing_languages,
):
    get_missing_languages.return_value = {
        "http://www.wikidata.org/entity/Q29937289": {"en", "nl"}
    }
    translation_list = [
        {
            "term": "http://www.wikidata.org/entity/Q29937289",
            "term_translation": "Datenkatalog",
            "lang_code": "de",
        },
        {
            "term": "http://www.wikidata.org/entity/Q29937289",
            "term_translation": "data catalog",
            "lang_code": "en",
        },
        {
            "term": "http://www.wikidata.org/entity/Q29937289",
            "term_translation": "datacatalogus",
            "lang_code": "nl",
        },
    ]
    expected_filtered_translation_list = translation_list[1:]

    load_and_translate_uri.return_value = translation_list
    get_action.return_value.return_value = {"success": "2 updated succesfully"}

    # three were fetched, the two of the missing languages are stored and counted
    assert resolve_labels({"theme": "http://www.wikidata.org/entity/Q29937289"}) == 2

    get_action.return_value.assert_called_once_with(
        {"ignore_auth": True, "defer_commit": True},
        {"data": expected_filtered_translation_list},
    )


class TestCollectValuesForField:
    """Test _collect_values_for_field function"""

    def test_collect_values_for_field_with_none(self):
        """Test _collect_values_for_field when value is None"""
        term_list = []
        result = _collect_values_for_field("theme", None, term_list)
        assert result == []
        assert result is term_list  # Should return the same list

    def test_collect_values_for_field_with_string(self):
        """Test _collect_values_for_field with a simple string value"""
        term_list = []
        result = _collect_values_for_field("theme", "http://example.com/theme", term_list)
        assert result == ["http://example.com/theme"]

    def test_collect_values_for_field_with_uriref(self):
        """Test _collect_values_for_field with a URIRef value"""
        term_list = []
        uri_ref = URIRef("http://example.com/theme")
        result = _collect_values_for_field("theme", uri_ref, term_list)
        assert result == ["http://example.com/theme"]

    def test_collect_values_for_field_with_list_of_strings(self):
        """Test _collect_values_for_field with a list of strings"""
        term_list = []
        result = _collect_values_for_field(
            "theme",
            ["http://example.com/theme1", "http://example.com/theme2"],
            term_list
        )
        assert result == ["http://example.com/theme1", "http://example.com/theme2"]

    def test_collect_values_for_field_with_list_of_urirefs(self):
        """Test _collect_values_for_field with a list of URIRefs"""
        term_list = []
        uri_refs = [URIRef("http://example.com/theme1"), URIRef("http://example.com/theme2")]
        result = _collect_values_for_field("theme", uri_refs, term_list)
        assert result == ["http://example.com/theme1", "http://example.com/theme2"]

    def test_collect_values_for_field_with_list_mixed_types(self):
        """Test _collect_values_for_field with a list containing strings and URIRefs"""
        term_list = []
        mixed_list = [
            "http://example.com/theme1",
            URIRef("http://example.com/theme2"),
            "http://example.com/theme3"
        ]
        result = _collect_values_for_field("theme", mixed_list, term_list)
        assert result == [
            "http://example.com/theme1",
            "http://example.com/theme2",
            "http://example.com/theme3"
        ]

    def test_collect_values_for_field_with_list_containing_dicts_nested_field(self):
        """Test _collect_values_for_field with a list containing dicts with nested fields"""
        term_list = []
        # qualified_relation has nested field "role" according to NESTED_FIELD_TRANSLATIONS
        value = [
            {
                "role": "http://example.com/role1",
                "other_field": "http://example.com/other"
            },
            {
                "role": "http://example.com/role2"
            }
        ]
        result = _collect_values_for_field("qualified_relation", value, term_list)
        # Should collect the nested "role" values, not "other_field"
        assert result == ["http://example.com/role1", "http://example.com/role2"]

    def test_collect_values_for_field_with_list_containing_dicts_no_nested_field(self):
        """Test _collect_values_for_field with a list containing dicts but field has no nested fields"""
        term_list = []
        # theme doesn't have nested fields in NESTED_FIELD_TRANSLATIONS
        value = [
            {
                "uri": "http://example.com/uri1",
                "name": "Theme 1"
            },
            {
                "uri": "http://example.com/uri2"
            }
        ]
        result = _collect_values_for_field("theme", value, term_list)
        # Should append the entire dict as-is (though this won't be a valid URI)
        # Actually, _append_value won't append dicts, so this will result in an empty list
        # Let me check the _append_value function - it only handles list, URIRef, and str
        assert result == []

    def test_collect_values_for_field_with_dict_nested_field(self):
        """Test _collect_values_for_field with a dict containing nested fields"""
        term_list = []
        # spatial_coverage has nested field "uri" according to NESTED_FIELD_TRANSLATIONS
        value = {
            "uri": "http://example.com/spatial",
            "name": "Some location"
        }
        result = _collect_values_for_field("spatial_coverage", value, term_list)
        # Should collect the nested "uri" value
        assert result == ["http://example.com/spatial"]

    def test_collect_values_for_field_with_dict_no_nested_field(self):
        """Test _collect_values_for_field with a dict but field has no nested fields"""
        term_list = []
        # theme doesn't have nested fields in NESTED_FIELD_TRANSLATIONS
        value = {
            "uri": "http://example.com/uri",
            "name": "Theme"
        }
        result = _collect_values_for_field("theme", value, term_list)
        # Should return term_list unchanged since theme has no nested fields
        assert result == []

    def test_collect_values_for_field_with_dict_nested_field_missing(self):
        """Test _collect_values_for_field with a dict that has nested field config but missing the nested key"""
        term_list = []
        # qualified_attribution has nested field "role" but it's missing
        value = {
            "other_field": "http://example.com/other"
        }
        result = _collect_values_for_field("qualified_attribution", value, term_list)
        # Should return term_list unchanged since "role" is not in the dict
        assert result == []

    def test_collect_values_for_field_with_list_containing_dicts_nested_field_missing(self):
        """Test _collect_values_for_field with list of dicts where nested field is missing in some"""
        term_list = []
        value = [
            {
                "role": "http://example.com/role1"
            },
            {
                "other_field": "http://example.com/other"
            },
            {
                "role": "http://example.com/role2"
            }
        ]
        result = _collect_values_for_field("qualified_relation", value, term_list)
        # Should collect only the "role" values that exist
        assert result == ["http://example.com/role1", "http://example.com/role2"]


@pytest.mark.usefixtures("field_lists")  # else it follows the dataset schema of the deployment it runs in
class TestTermsInPackageDictWithResources:
    """Test terms_in_package_dict with resources and access_services"""

    def test_terms_in_package_dict_with_resource_and_access_service(self):
        """Test terms_in_package_dict where package has a resource with an access_service"""
        package_dict = {
            "theme": "http://example.com/theme",
            "resources": [
                {
                    "name": "Resource 1",
                    "format": "http://example.com/format",
                    "access_services": [
                        {
                            "access_rights": "http://example.com/access_rights",
                            "language": "http://example.com/language",
                            "theme": "http://example.com/service_theme"
                        }
                    ]
                }
            ]
        }
        result = terms_in_package_dict(package_dict)
        expected_uris = {
            "http://example.com/theme",
            "http://example.com/format",
            "http://example.com/access_rights",
            "http://example.com/language",
            "http://example.com/service_theme"
        }
        assert set(result) == expected_uris

    def test_terms_in_package_dict_with_multiple_resources_and_access_services(self):
        """Test terms_in_package_dict with multiple resources, each with access_services"""
        package_dict = {
            "theme": "http://example.com/theme",
            "resources": [
                {
                    "name": "Resource 1",
                    "format": "http://example.com/format1",
                    "access_services": [
                        {
                            "access_rights": "http://example.com/access_rights1",
                            "language": "http://example.com/language1"
                        }
                    ]
                },
                {
                    "name": "Resource 2",
                    "format": "http://example.com/format2",
                    "access_services": [
                        {
                            "access_rights": "http://example.com/access_rights2",
                            "theme": "http://example.com/service_theme2"
                        },
                        {
                            "language": "http://example.com/language2"
                        }
                    ]
                }
            ]
        }
        result = terms_in_package_dict(package_dict)
        expected_uris = {
            "http://example.com/theme",
            "http://example.com/format1",
            "http://example.com/format2",
            "http://example.com/access_rights1",
            "http://example.com/access_rights2",
            "http://example.com/language1",
            "http://example.com/language2",
            "http://example.com/service_theme2"
        }
        assert set(result) == expected_uris

    def test_terms_in_package_dict_with_resource_no_access_service(self):
        """Test terms_in_package_dict with resource but no access_service"""
        package_dict = {
            "theme": "http://example.com/theme",
            "resources": [
                {
                    "name": "Resource 1",
                    "format": "http://example.com/format"
                }
            ]
        }
        result = terms_in_package_dict(package_dict)
        expected_uris = {
            "http://example.com/theme",
            "http://example.com/format"
        }
        assert set(result) == expected_uris

    def test_terms_in_package_dict_with_publisher_and_creator(self):
        """Regression test: publisher_type/type nested inside publisher and creator
        must be collected. See NESTED_FIELD_TRANSLATIONS for "publisher"/"creator" -
        those nested rules only fire if "publisher"/"creator" are in PACKAGE_REPLACE_FIELDS."""
        package_dict = {
            "publisher": [
                {
                    "uri": "http://example.com/publisher-agent",
                    "name": "Example Publisher",
                    "publisher_type": [
                        "http://purl.org/adms/publishertype/Academia-ScientificOrganisation"
                    ],
                    "type": "http://example.com/publisher-type",
                }
            ],
            "creator": [
                {
                    "uri": "http://example.com/creator-agent",
                    "name": "Example Creator",
                    "publisher_type": ["http://example.com/creator-publisher-type"],
                    "type": "http://example.com/creator-type",
                }
            ],
        }
        result = terms_in_package_dict(package_dict)
        expected_uris = {
            "http://purl.org/adms/publishertype/Academia-ScientificOrganisation",
            "http://example.com/publisher-type",
            "http://example.com/creator-publisher-type",
            "http://example.com/creator-type",
        }
        assert set(result) == expected_uris

    def test_terms_in_package_dict_with_qualified_attribution_agent(self):
        """An agent of a qualified attribution is an agent like a publisher or a
        creator: its publisher_type, type and country(ies) are all collected."""
        package_dict = {
            "qualified_attribution": [
                {
                    "role": "http://example.com/role",
                    "agent": [
                        {
                            "name": "Example Agent",
                            "publisher_type": ["http://example.com/agent-publisher-type"],
                            "type": "http://example.com/agent-type",
                            "country": [
                                "http://publications.europa.eu/resource/authority/country/DEU",
                                "http://publications.europa.eu/resource/authority/country/FRA",
                            ],
                        }
                    ],
                }
            ]
        }
        result = terms_in_package_dict(package_dict)
        expected_uris = {
            "http://example.com/role",
            "http://example.com/agent-publisher-type",
            "http://example.com/agent-type",
            "http://publications.europa.eu/resource/authority/country/DEU",
            "http://publications.europa.eu/resource/authority/country/FRA",
        }
        assert set(result) == expected_uris

    def test_terms_in_package_dict_with_resource_access_service_empty_list(self):
        """Test terms_in_package_dict with resource where access_service is empty list"""
        package_dict = {
            "theme": "http://example.com/theme",
            "resources": [
                {
                    "name": "Resource 1",
                    "format": "http://example.com/format",
                    "access_services": []
                }
            ]
        }
        result = terms_in_package_dict(package_dict)
        expected_uris = {
            "http://example.com/theme",
            "http://example.com/format"
        }
        assert set(result) == expected_uris


@pytest.mark.usefixtures("field_lists")
class TestResolveLabelsEdgeCases:
    """Test resolve_labels edge cases"""

    @patch("ckanext.fairdatapoint.labels.get_missing_languages")
    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    @patch("ckan.plugins.toolkit.get_action")
    def test_resolve_labels_empty_filtered_translation_list(
        self,
        get_action,
        load_and_translate_uri,
        get_missing_languages,
    ):
        """Test resolve_labels when filtered_translation_list is empty (unsupported languages)"""
        get_missing_languages.return_value = {
            "http://www.wikidata.org/entity/Q29937289": {"en", "nl"}
        }
        # Translation list with only unsupported language codes (not in the languages of the catalogue)
        translation_list = [
            {
                "term": "http://www.wikidata.org/entity/Q29937289",
                "term_translation": "Datenkatalog",
                "lang_code": "de",  # Not one of the languages of the catalogue ("en", "nl")
            },
            {
                "term": "http://www.wikidata.org/entity/Q29937289",
                "term_translation": "カタログ",
                "lang_code": "ja",  # Not one of the languages of the catalogue
            },
        ]

        load_and_translate_uri.return_value = translation_list

        result = resolve_labels({"theme": "http://www.wikidata.org/entity/Q29937289"})

        # Should return 0 when filtered_translation_list is empty
        assert result == 0
        # Should not call term_translation_update_many since filtered list is empty
        get_action.return_value.assert_not_called()


@pytest.mark.usefixtures("field_lists")
class TestResolveLabelsMissingLanguages:
    """A term that is known in one language still gets its other languages resolved,
    without touching the translations that are already there."""

    TERM = "https://publications.europa.eu/resource/authority/country/DEU"
    FETCHED = [
        {"term": TERM, "term_translation": "Germany", "lang_code": "en"},
        {"term": TERM, "term_translation": "Duitsland", "lang_code": "nl"},
    ]

    @patch("ckanext.fairdatapoint.labels.get_missing_languages")
    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    @patch("ckan.plugins.toolkit.get_action")
    def test_only_the_missing_language_is_stored(
        self, get_action, load_and_translate_uri, get_missing_languages
    ):
        get_missing_languages.return_value = {self.TERM: {"nl"}}
        load_and_translate_uri.return_value = self.FETCHED
        get_action.return_value.return_value = {"success": "1 updated succesfully"}

        stored = resolve_labels({"creator": [{"country": [self.TERM]}]})

        get_action.return_value.assert_called_once_with(
            {"ignore_auth": True, "defer_commit": True},
            {"data": [self.FETCHED[1]]},
        )
        # the number of stored labels, not of the fetched ones
        assert stored == 1

    @patch("ckanext.fairdatapoint.labels.get_missing_languages")
    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    @patch("ckan.plugins.toolkit.get_action")
    def test_nothing_is_stored_when_the_source_has_no_missing_language(
        self, get_action, load_and_translate_uri, get_missing_languages
    ):
        get_missing_languages.return_value = {self.TERM: {"nl"}}
        load_and_translate_uri.return_value = [self.FETCHED[0]]

        assert resolve_labels({"creator": [{"country": [self.TERM]}]}) == 0
        get_action.return_value.assert_not_called()

    @patch("ckanext.fairdatapoint.labels.get_missing_languages")
    def test_nothing_is_fetched_when_every_language_is_known(self, get_missing_languages):
        get_missing_languages.return_value = {}

        assert resolve_labels({"creator": [{"country": [self.TERM]}]}) == -1


@pytest.mark.usefixtures("field_lists")
class TestUnavailableLanguagesCache:
    """A language the source does not have is only asked for once per harvest run."""

    TERM = "http://publications.europa.eu/resource/authority/country/DEU"
    ENGLISH_ONLY = [{"term": TERM, "term_translation": "Germany", "lang_code": "en"}]

    @pytest.fixture(autouse=True)
    def clean_cache(self):
        run_scope._run_stores.clear()
        run_scope._current_run.set(None)
        yield
        run_scope._run_stores.clear()
        run_scope._current_run.set(None)

    @staticmethod
    def _resolve(term, missing):
        with patch(
            "ckanext.fairdatapoint.labels.get_missing_languages",
            return_value=missing,
        ), patch("ckan.plugins.toolkit.get_action"), patch.object(
            labels, "forget_finished_runs"
        ):
            return resolve_labels({"theme": term})

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_a_language_the_source_lacks_is_asked_for_once_per_run(self, load):
        load.return_value = self.ENGLISH_ONLY
        start_run("job-1")

        self._resolve(self.TERM, {self.TERM: {"nl"}})
        self._resolve(self.TERM, {self.TERM: {"nl"}})
        self._resolve(self.TERM, {self.TERM: {"nl"}})

        assert load.call_count == 1

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_only_the_unavailable_language_is_skipped(self, load):
        load.return_value = self.ENGLISH_ONLY
        start_run("job-1")
        self._resolve(self.TERM, {self.TERM: {"nl"}})

        # another language of the same term is still asked for
        self._resolve(self.TERM, {self.TERM: {"nl", "en"}})

        assert load.call_count == 2

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_nothing_is_cached_without_a_run(self, load):
        load.return_value = self.ENGLISH_ONLY

        self._resolve(self.TERM, {self.TERM: {"nl"}})
        self._resolve(self.TERM, {self.TERM: {"nl"}})

        assert load.call_count == 2
        assert run_scope._run_stores == {}

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_a_run_does_not_use_what_another_run_found(self, load):
        load.return_value = self.ENGLISH_ONLY
        start_run("job-1")
        self._resolve(self.TERM, {self.TERM: {"nl"}})

        start_run("job-2")
        self._resolve(self.TERM, {self.TERM: {"nl"}})

        assert load.call_count == 2

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_a_language_that_was_returned_is_not_remembered_as_unavailable(self, load):
        load.return_value = self.ENGLISH_ONLY + [
            {"term": self.TERM, "term_translation": "Duitsland", "lang_code": "nl"}
        ]
        start_run("job-1")

        self._resolve(self.TERM, {self.TERM: {"nl"}})

        assert run_scope._run_stores["job-1"][labels.UNAVAILABLE_LANGUAGES] == {}

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_a_term_that_could_not_be_fetched_is_asked_for_again_by_the_next_dataset(self, load):
        # The host did not answer: that says nothing about the languages of the source
        load.return_value = []
        start_run("job-1")

        with patch(
            "ckanext.fairdatapoint.resolver.resolvable_label_resolver.is_unreachable", return_value=True
        ):
            self._resolve(self.TERM, {self.TERM: {"nl"}})
            self._resolve(self.TERM, {self.TERM: {"nl"}})

        assert load.call_count == 2
        assert run_scope._run_stores["job-1"][labels.UNAVAILABLE_LANGUAGES] == {}

    @patch(
        "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri"
    )
    def test_a_term_the_source_answered_for_without_the_language_is_not_asked_for_again(self, load):
        load.return_value = []
        start_run("job-1")

        with patch(
            "ckanext.fairdatapoint.resolver.resolvable_label_resolver.is_unreachable", return_value=False
        ):
            self._resolve(self.TERM, {self.TERM: {"nl"}})
            self._resolve(self.TERM, {self.TERM: {"nl"}})

        assert load.call_count == 1


def test_the_dcat_harvester_hands_over_its_harvest_job():
    from unittest.mock import MagicMock

    from ckanext.fairdatapoint.harvesters import FairDataPointCivityHarvester

    run_scope._current_run.set(None)
    job = MagicMock(id="job-42")

    url, errors = FairDataPointCivityHarvester().before_download("http://example.com", job)

    assert (url, errors) == ("http://example.com", [])
    assert run_scope.current_run() == "job-42"
    run_scope._current_run.set(None)


class TestTermsFromTheDatasetSchema:
    """The terms to resolve are the ones the dataset schema marks (ckanext-gdi-userportal answers that), and the
    field lists of this extension are what a deployment without it uses."""

    PACKAGE = {"theme": ["http://example.com/theme"], "colour": "http://example.com/colour"}

    @staticmethod
    def _action(answer):
        return patch("ckanext.fairdatapoint.labels.toolkit.get_action", return_value=lambda context, data: answer)

    def test_the_terms_are_the_ones_the_schema_answers_that_can_be_resolved(self):
        answer = {"terms": ["http://example.com/colour", "not-a-uri", "http://example.com/theme", 5]}

        with self._action(answer):
            terms = terms_in_package_dict(dict(self.PACKAGE))

        assert terms == ["http://example.com/colour", "http://example.com/theme"]

    def test_the_action_is_asked_for_the_dataset_without_authorisation_checks(self):
        asked = []

        def action(context, data):
            asked.append((context, data))
            return {"terms": []}

        with patch("ckanext.fairdatapoint.labels.toolkit.get_action", return_value=action) as get_action:
            assert terms_in_package_dict(self.PACKAGE) == []

        get_action.assert_called_once_with("gdi_terms_to_translate")
        assert asked == [({"ignore_auth": True}, {"package": self.PACKAGE})]

    def test_a_schema_with_no_terms_is_an_answer_too(self):
        with self._action({"terms": []}):
            assert terms_in_package_dict(dict(self.PACKAGE)) == []

    def test_the_answer_is_used_as_it_is_where_it_differs_from_the_field_lists(self):
        # What the schema marks is what the catalogue shows as a label, so that is what is stored: the
        # rights of an access service are in the field lists and not marked, an activity type is the reverse
        package = {
            "resources": [{"access_services": [{"rights": "http://example.com/rights"}]}],
            "activity_type": "http://example.com/activity",
        }

        with self._action({"terms": ["http://example.com/activity"]}):
            from_the_schema = terms_in_package_dict(dict(package))
        with patch("ckanext.fairdatapoint.labels._terms_from_schema", return_value=None):
            from_the_field_lists = terms_in_package_dict(dict(package))

        assert from_the_schema == ["http://example.com/activity"]
        assert from_the_field_lists == ["http://example.com/rights"]

    def test_an_empty_answer_for_a_dataset_with_terms_is_said_in_the_log(self, caplog):
        # An action that swallows a read error answers like a schema without marks: no labels, and no other trace
        with self._action({"terms": []}), caplog.at_level("WARNING", logger=labels.log.name):
            assert terms_in_package_dict(dict(self.PACKAGE)) == []

        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        assert "marks no term to resolve" in message and "http://example.com/theme" in message

    def test_an_empty_answer_for_a_dataset_without_terms_is_not(self, caplog):
        with self._action({"terms": []}), caplog.at_level("WARNING", logger=labels.log.name):
            assert terms_in_package_dict({"colour": "http://example.com/colour"}) == []

        assert caplog.records == []

    def test_an_answer_with_terms_is_not(self, caplog):
        with self._action({"terms": ["http://example.com/theme"]}), caplog.at_level("WARNING", logger=labels.log.name):
            terms_in_package_dict(dict(self.PACKAGE))

        assert caplog.records == []

    @pytest.fixture
    def no_run(self):
        """No harvest run known at the start, and none left behind at the end."""
        run_scope._run_stores.clear()
        run_scope._current_run.set(None)
        yield
        run_scope._run_stores.clear()
        run_scope._current_run.set(None)

    def test_the_empty_answer_is_said_once_per_harvest_run(self, caplog, no_run):
        start_run("job-1")
        with self._action({"terms": []}), caplog.at_level("WARNING", logger=labels.log.name):
            terms_in_package_dict(dict(self.PACKAGE))
            terms_in_package_dict(dict(self.PACKAGE))

        assert len(caplog.records) == 1

    @staticmethod
    def said(caplog):
        # Only what labels says: starting a run may log of its own, where the harvest jobs cannot be asked
        return [record for record in caplog.records if record.name == labels.log.name]

    def test_the_empty_answer_is_said_again_in_the_next_harvest_run(self, caplog, no_run):
        with self._action({"terms": []}), caplog.at_level("WARNING", logger=labels.log.name):
            start_run("job-1")
            terms_in_package_dict(dict(self.PACKAGE))
            start_run("job-2")
            terms_in_package_dict(dict(self.PACKAGE))
            terms_in_package_dict(dict(self.PACKAGE))

        assert len(self.said(caplog)) == 2

    def test_the_empty_answer_is_said_for_every_dataset_when_no_harvest_run_is_known(self, caplog, no_run):
        # Nothing keeps count of what was said without a run: the warning is repeated rather than lost
        with self._action({"terms": []}), caplog.at_level("WARNING", logger=labels.log.name):
            terms_in_package_dict(dict(self.PACKAGE))
            terms_in_package_dict(dict(self.PACKAGE))

        assert len(self.said(caplog)) == 2

    def test_a_run_that_has_said_it_does_not_scan_the_field_lists_again(self, no_run):
        start_run("job-1")
        with self._action({"terms": []}):
            terms_in_package_dict(dict(self.PACKAGE))
            with patch("ckanext.fairdatapoint.labels._terms_from_field_lists") as scan:
                terms_in_package_dict(dict(self.PACKAGE))

        scan.assert_not_called()

    @pytest.mark.parametrize("failure", [KeyError("gdi_terms_to_translate"), RuntimeError("no app")])
    def test_a_deployment_without_the_action_uses_the_field_lists(self, failure):
        with patch("ckanext.fairdatapoint.labels.toolkit.get_action", side_effect=failure):
            terms = terms_in_package_dict(dict(self.PACKAGE))

        assert terms == ["http://example.com/theme"]  # theme is in the lists, colour is not

    @pytest.mark.parametrize("answer", [None, "text", [], {}, {"terms": "text"}, {"terms": None}])
    def test_an_answer_that_is_not_a_list_of_terms_uses_the_field_lists(self, answer):
        with self._action(answer):
            terms = terms_in_package_dict(dict(self.PACKAGE))

        assert terms == ["http://example.com/theme"]

    def test_an_action_that_fails_uses_the_field_lists(self):
        def failing(context, data):
            raise ValueError("boom")

        with patch("ckanext.fairdatapoint.labels.toolkit.get_action", return_value=failing):
            terms = terms_in_package_dict(dict(self.PACKAGE))

        assert terms == ["http://example.com/theme"]


class TestAFormLanguageThroughResolveLabels:
    """A form language of the dataset schema is resolved and stored by the whole path, not only asked for."""

    TERM = "http://example.com/term/health"
    GRAPH = """
        @prefix skos: <http://www.w3.org/2004/02/skos/core#> .
        <%s> skos:prefLabel "Health"@en, "Gezondheid"@nl, "Gesundheit"@de-DE, "Santé"@fr .
    """ % TERM

    @staticmethod
    def actions(known_languages, updated):
        def term_translation_show(context, data):
            return [
                {"term": data_term, "term_translation": "known", "lang_code": language}
                for data_term in data["terms"]
                for language in known_languages
            ]

        def term_translation_update_many(context, data):
            updated.extend(data["data"])
            return {"success": "%d updated" % len(data["data"])}

        actions = {
            "term_translation_show": term_translation_show,
            "term_translation_update_many": term_translation_update_many,
        }
        return patch("ckan.plugins.toolkit.get_action", side_effect=lambda name: actions[name])

    def test_the_label_in_the_form_language_is_stored_and_the_known_ones_are_left_alone(self):
        updated = []
        resolver = labels.resolvable_label_resolver()
        resolver.label_graph = labels_graph(self.GRAPH)

        with patch.object(labels, "resolve_languages", return_value=("en", "nl", "de")), patch.object(
            labels, "_terms_from_schema", return_value=None
        ), patch.object(labels, "forget_finished_runs"), patch.object(
            labels, "resolvable_label_resolver", return_value=resolver
        ), patch.object(labels.resolvable_label_resolver, "load_graph", create=True), self.actions({"en", "nl"}, updated):
            result = resolve_labels({"theme": self.TERM})

        # English and Dutch are known and not stored again, French is not a language of the catalogue
        assert result == 1
        assert updated == [{"term": self.TERM, "term_translation": "Gesundheit", "lang_code": "de"}]

    def test_a_schema_that_marks_nothing_resolves_nothing_and_asks_nobody(self):
        def action(context, data):
            return {"terms": []}

        with patch("ckanext.fairdatapoint.labels.toolkit.get_action", return_value=action), patch.object(
            labels, "resolve_languages", return_value=("en", "nl")
        ), patch.object(labels, "forget_finished_runs"), patch.object(
            labels, "resolvable_label_resolver"
        ) as resolver, patch("ckanext.fairdatapoint.resolver.requests.get") as get, patch.object(
            labels, "get_missing_languages", return_value={}
        ):
            result = resolve_labels({"theme": self.TERM})

        # nothing to resolve: no resolver is made and no host is asked
        assert result == -1
        resolver.assert_not_called()
        get.assert_not_called()


def labels_graph(turtle):
    from rdflib import Graph

    return Graph().parse(data=turtle, format="turtle")


@pytest.mark.usefixtures("field_lists")
class TestTheLanguagesAreReadOnce:
    """The languages come from the dataset schema through an action: a dataset reads them once, and every
    step of its resolution uses that answer, so they cannot disagree and the action is not asked per term."""

    TERMS = ["http://example.com/a", "http://example.com/b", "http://example.com/c"]

    def test_one_read_serves_the_check_of_the_terms_and_the_fetch_of_each_one(self):
        with patch("ckanext.fairdatapoint.labels.resolve_languages", return_value=("en", "nl", "de")) as read, patch(
            "ckanext.fairdatapoint.labels.get_missing_languages", return_value={term: {"de"} for term in self.TERMS}
        ) as missing, patch(
            "ckanext.fairdatapoint.resolver.resolvable_label_resolver.load_and_translate_uri", return_value=[]
        ) as load, patch("ckan.plugins.toolkit.get_action"), patch.object(labels, "forget_finished_runs"):
            resolve_labels({"theme": self.TERMS})

        read.assert_called_once_with()
        assert missing.call_args.args[1] == ["en", "nl", "de"]
        assert [call.args[1] for call in load.call_args_list] == [["en", "nl", "de"]] * len(self.TERMS)
