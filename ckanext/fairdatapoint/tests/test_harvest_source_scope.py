# SPDX-FileCopyrightText: 2026 Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The datasets and series of a harvest source are kept apart from those of another source that holds the same
GUID. Against a real database: what these queries select cannot be told from a mock of the session.

The fixture resets the database of the CKAN configuration the tests run with (``--ckan-ini``), like every
database test of CKAN: do not point it at a database that holds data.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest
from ckan import model
from ckan.plugins import toolkit

from ckanext.fairdatapoint.harvesters.civity_harvester import CivityHarvester

MODULE = "ckanext.fairdatapoint.harvesters.civity_harvester"
DATASET = "dataset=https://fdp.example.org/dataset/shared"
SERIES = "dataseries=https://fdp.example.org/series/shared"
OTHER_DATASET = "dataset=https://fdp.example.org/dataset/other"


class _Harvester(CivityHarvester):
    """What the converter hands the import is set by the test; the record provider answers with the GUIDs."""

    guids = ()

    def setup_record_provider(self, harvest_url, harvest_config_dict):
        self.record_provider = MagicMock()
        self.record_provider.get_record_ids.side_effect = lambda: iter(self.guids)

    def setup_record_to_package_converter(self, harvest_url, harvest_config_dict):
        self.record_to_package_converter = MagicMock()
        self.record_to_package_converter.record_to_package.side_effect = lambda *args, **kwargs: {
            "title": "T", "name": "t", "owner_org": "org", "resources": [],
        }

    @staticmethod
    def _get_user_name():
        return "test-user"


@pytest.fixture(autouse=True)
def _needs_a_ckan_database():
    # Before the plugins are loaded: a load that fails halfway on a host without a CKAN configuration leaves
    # plugins behind that break the tests which follow.
    if not toolkit.config.get("sqlalchemy.url"):
        pytest.skip("needs a CKAN configuration with a database: run pytest with --ckan-ini")


@pytest.fixture
def harvester():
    instance = _Harvester()
    instance.guids = ()
    yield instance
    vars(instance).pop("guids", None)


@pytest.fixture
def harvest_db(clean_db, migrate_db_for):
    # The tables of the harvest plugin, which a plugin has to be loaded for (see the mark of the tests).
    # The migrations of ckanext-harvest call logging.config.fileConfig, which disables every logger that
    # exists and replaces the handlers of the root logger: put the logging back as it was, or the tests that
    # follow no longer see the log records of the code they test.
    root = logging.getLogger()
    root_state = (root.level, list(root.handlers))
    disabled = {
        name: logger.disabled
        for name, logger in logging.Logger.manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }

    migrate_db_for("harvest")

    root.setLevel(root_state[0])
    root.handlers[:] = root_state[1]
    for name, was_disabled in disabled.items():
        logging.getLogger(name).disabled = was_disabled


def _harvest():
    # Not imported at the top: importing the harvest model changes how the tests collected after this one
    # behave on a host without a CKAN application, where this module is skipped by its fixtures.
    from ckanext.harvest import model as harvest_model

    return harvest_model


def _source(name):
    source = _harvest().HarvestSource(url=f"https://fdp.example.org/{name}", type="fair_data_point_harvester", active=True)
    source.save()
    return source


def _job(source):
    job = _harvest().HarvestJob()
    job.source = source
    job.save()
    return job


def _package(name, package_type="dataset", guid=None):
    package = model.Package(name=name, type=package_type, state="active")
    model.Session.add(package)
    if guid:
        package.extras["guid"] = guid
    model.Session.commit()
    return package


def _current_object(source, guid, package=None, status="change"):
    harvest_object = _harvest().HarvestObject(
        guid=guid,
        job=_job(source),
        package_id=package.id if package else None,
        current=True,
        extras=[_harvest().HarvestObjectExtra(key="status", value=status)],
    )
    harvest_object.save()
    return harvest_object


def _is_current(harvest_object):
    model.Session.expire_all()
    return model.Session.get(_harvest().HarvestObject, harvest_object.id).current


@pytest.mark.ckan_config("ckan.plugins", "harvest scheming_datasets")
@pytest.mark.usefixtures("with_plugins", "harvest_db")
class TestTwoSourcesWithTheSameGuid:
    def test_a_dataset_that_left_one_source_stays_current_in_the_other(self, harvester):
        source_a, source_b = _source("a"), _source("b")
        object_a = _current_object(source_a, DATASET, _package("dataset-a"))
        object_b = _current_object(source_b, DATASET, _package("dataset-b"))
        harvester.guids = {OTHER_DATASET}  # source A no longer has the dataset; the guid is still in source B

        result = harvester.gather_stage(_job(source_a))

        assert len(result) == 2  # the new dataset, and the delete of the one that left source A
        assert _is_current(object_a) is False
        assert _is_current(object_b) is True

    def test_an_import_clears_the_current_object_of_its_own_source_only(self, harvester):
        source_a, source_b = _source("a"), _source("b")
        package_a, package_b = _package("dataset-a"), _package("dataset-b")
        old_a = _current_object(source_a, DATASET, package_a)
        object_b = _current_object(source_b, DATASET, package_b)
        new_a = _current_object(source_a, DATASET, package_a)
        new_a.current = False
        new_a.content = "<rdf/>"
        new_a.save()

        with patch(f"{MODULE}.start_run"), patch.object(
            _Harvester, "_create_or_update_package", return_value=package_a.id
        ):
            result = harvester.import_stage(new_a)

        assert result is True
        assert _is_current(new_a) is True
        assert _is_current(old_a) is False
        assert _is_current(object_b) is True

    def test_a_dataset_is_linked_to_the_series_of_its_own_source_only(self, harvester):
        source_a, source_b = _source("a"), _source("b")
        series_b = _package("series-b", "dataset_series", guid=SERIES)
        _current_object(source_b, SERIES, series_b)
        dataset = _current_object(source_a, DATASET, _package("dataset-a"))
        dataset.content = "<rdf/>"
        dataset.save()

        with patch(f"{MODULE}.start_run"), patch.object(_Harvester, "_create_or_update_package", return_value="x"):
            harvester.import_stage(dataset)
        mapping_of_a = harvester.record_to_package_converter.record_to_package.call_args.kwargs["series_mapping"]

        # the series of source B is not source A's to link to
        assert mapping_of_a == {}

        series_a = _package("series-a", "dataset_series", guid=SERIES + "-a")
        _current_object(source_a, SERIES + "-a", series_a)
        with patch(f"{MODULE}.start_run"), patch.object(_Harvester, "_create_or_update_package", return_value="x"):
            harvester.import_stage(dataset)
        mapping_of_a = harvester.record_to_package_converter.record_to_package.call_args.kwargs["series_mapping"]

        assert mapping_of_a == {SERIES + "-a": {"id": series_a.id}}
