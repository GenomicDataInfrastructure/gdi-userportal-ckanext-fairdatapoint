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
    #: the name the converter gives the package; None leaves it out, as the converter of an FDP does
    name = "t"

    def setup_record_provider(self, harvest_url, harvest_config_dict):
        self.record_provider = MagicMock()
        self.record_provider.get_record_ids.side_effect = lambda: iter(self.guids)

    def setup_record_to_package_converter(self, harvest_url, harvest_config_dict):
        self.record_to_package_converter = MagicMock()
        self.record_to_package_converter.record_to_package.side_effect = lambda *args, **kwargs: {
            "title": "T", "owner_org": "org", "resources": [], **({"name": self.name} if self.name else {}),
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
    for attribute in ("guids", "name"):
        vars(instance).pop(attribute, None)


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


@pytest.mark.ckan_config("ckan.plugins", "harvest scheming_datasets")
@pytest.mark.usefixtures("with_plugins", "harvest_db")
class TestADatasetKeepsItsName:
    """Generating a name again counts the dataset's own name as taken: each harvest would number it differently."""

    @staticmethod
    def stored_names(harvester, harvest_object, package):
        names = []

        def store(self, package_dict, create_or_update, context, harvest_object, *args):
            names.append(package_dict["name"])
            return package.id

        with patch(f"{MODULE}.start_run"), patch.object(_Harvester, "_create_or_update_package", store):
            assert harvester.import_stage(harvest_object) is True
        return names

    def test_an_update_keeps_the_stored_name_harvest_after_harvest(self, harvester):
        harvester.name = None
        source = _source("a")
        package = _package("stored-name")
        names = []
        for _ in range(3):
            harvest_object = _current_object(source, DATASET, package)
            harvest_object.content = "<rdf/>"
            harvest_object.save()
            names += self.stored_names(harvester, harvest_object, package)

        # `_gen_new_name` would give "t", "t1", ... here, and never the name the dataset has
        assert names == ["stored-name"] * 3

    def test_a_dataset_whose_title_changed_keeps_its_name_and_so_its_url(self, harvester):
        harvester.name = None
        source = _source("a")
        package = _package("first-title")
        harvest_object = _current_object(source, DATASET, package)
        harvest_object.content = "<rdf/>"
        harvest_object.save()

        # The converter hands the title "T", which is not the title the name was made from
        assert self.stored_names(harvester, harvest_object, package) == ["first-title"]

    def test_a_new_dataset_gets_a_name_made_from_its_title(self, harvester):
        harvester.name = None
        source = _source("a")
        harvest_object = _current_object(source, DATASET, status="new")
        harvest_object.content = "<rdf/>"
        harvest_object.save()
        package = _package("something-else")

        (name,) = self.stored_names(harvester, harvest_object, package)
        assert name.startswith("t") and name != "something-else"


@pytest.mark.ckan_config(
    "ckan.plugins", "harvest dcat dcat_rdf_harvester fairdatapointharvester scheming_datasets"
)
@pytest.mark.usefixtures("with_plugins", "harvest_db")
class TestADcatRdfSourceWithTheFairDataPointProfile:
    """
    The FDP profile resolves labels while ckanext-dcat parses a `dcat_rdf` source, in its gather stage. Only the
    `before_download` hook of the FDP plugin tells it which harvest job that is: without it the label caches of
    the job are not scoped to it, and what a failed URI cost is remembered for the whole process.
    """

    def test_the_labels_of_the_gather_stage_are_resolved_within_the_harvest_job(self):
        from ckanext.dcat.harvesters.rdf import DCATRDFHarvester

        from ckanext.fairdatapoint import profiles
        from ckanext.fairdatapoint.run_scope import current_run, start_run

        record = (
            "@prefix dcat: <http://www.w3.org/ns/dcat#> . @prefix dct: <http://purl.org/dc/terms/> .\n"
            "<https://fdp.example.org/dataset/1> a dcat:Dataset ; dct:title \"A dataset\" .\n"
        )
        context = {"user": toolkit.get_action("get_site_user")({"ignore_auth": True}, {})["name"], "ignore_auth": True}
        organization = toolkit.get_action("organization_create")(dict(context), {"name": "fdp-org"})
        created = toolkit.get_action("harvest_source_create")(
            dict(context),
            {
                "name": "fdp-dcat-source",
                "title": "A dcat_rdf source",
                "url": "https://fdp.example.org/dcat",
                "source_type": "dcat_rdf",
                "owner_org": organization["id"],
                "frequency": "MANUAL",
                "config": '{"profile": "fairdatapoint_dcat_ap", "rdf_format": "text/turtle"}',
            },
        )
        source = model.Session.get(_harvest().HarvestSource, created["id"])
        job = _job(source)
        start_run(None)
        seen = []

        def resolve_labels(package_dict):
            seen.append(current_run())

        try:
            with patch.object(profiles, "resolve_labels", resolve_labels), patch.object(
                DCATRDFHarvester, "_get_content_and_type", return_value=(record, "text/turtle")
            ):
                guids = DCATRDFHarvester().gather_stage(job)
        finally:
            start_run(None)

        gather_errors = [error.message for error in _harvest().HarvestGatherError.filter(harvest_job_id=job.id)]
        # the dataset was parsed, which is when the labels are resolved
        assert guids, gather_errors
        assert seen and set(seen) == {job.id}

@pytest.mark.ckan_config("ckan.plugins", "harvest scheming_datasets")
@pytest.mark.usefixtures("with_plugins", "harvest_db")
class TestASourceWhoseHistoryWasClearedAdoptsItsDatasets:
    """
    `clear-history` without `-k` deletes every harvest object of a source and keeps its datasets: the next harvest
    takes each record for new. It must update the dataset it already has, as the DCAT RDF harvester does, and
    must not take over what another source or organization owns.
    """

    # The guid extra of a dataset is the last value of its identifier, not the whole identifier
    GUID_VALUE = "https://fdp.example.org/dataset/shared"

    @staticmethod
    def organization(name):
        group = model.Group(name=name, type="organization", is_organization=True)
        model.Session.add(group)
        model.Session.commit()
        return group

    @staticmethod
    def source_in(organization, name):
        source = _source(name)
        # The harvest source is a package of its own, which has the organization
        model.Session.add(
            model.Package(
                id=source.id, name=f"source-{name}", type="harvest", owner_org=organization.id, url=source.url
            )
        )
        model.Session.commit()
        return source

    @staticmethod
    def new_object(source, guid=DATASET):
        harvest_object = _current_object(source, guid, status="new")
        harvest_object.current = False
        harvest_object.content = "<rdf/>"
        harvest_object.save()
        return harvest_object

    @staticmethod
    def import_(harvester, harvest_object):
        calls = []

        def store(self, package_dict, create_or_update, context, harvest_object, *args):
            calls.append((create_or_update, package_dict["id"], package_dict["name"]))
            return package_dict["id"]

        harvester.name = None
        with patch(f"{MODULE}.start_run"), patch.object(_Harvester, "_create_or_update_package", store):
            assert harvester.import_stage(harvest_object) is True
        return calls

    def package(self, name, organization, guid=GUID_VALUE):
        package = model.Package(name=name, type="dataset", state="active", owner_org=organization.id)
        model.Session.add(package)
        package.extras["guid"] = guid
        model.Session.commit()
        return package

    def test_a_dataset_without_any_harvest_object_is_updated_not_copied(self, harvester):
        organization = self.organization("org-a")
        source = self.source_in(organization, "a")
        package = self.package("kept-name", organization)

        calls = self.import_(harvester, self.new_object(source))

        assert calls == [("update", package.id, "kept-name")]

    def test_the_object_points_at_the_adopted_dataset_afterwards(self, harvester):
        organization = self.organization("org-a")
        source = self.source_in(organization, "a")
        package = self.package("kept-name", organization)
        harvest_object = self.new_object(source)

        self.import_(harvester, harvest_object)

        model.Session.expire_all()
        refreshed = model.Session.get(_harvest().HarvestObject, harvest_object.id)
        assert refreshed.package_id == package.id and refreshed.current is True

    def test_a_record_the_source_never_had_is_created(self, harvester):
        organization = self.organization("org-a")
        source = self.source_in(organization, "a")
        self.package("another-record", organization, guid="https://fdp.example.org/dataset/other")

        calls = self.import_(harvester, self.new_object(source))

        assert [call[0] for call in calls] == ["create"]

    def test_a_dataset_an_active_source_imported_is_not_taken_over(self, harvester):
        organization = self.organization("org-a")
        source_a, source_b = self.source_in(organization, "a"), self.source_in(organization, "b")
        package_b = self.package("owned-by-b", organization)
        _current_object(source_b, DATASET, package_b)

        calls = self.import_(harvester, self.new_object(source_a))

        assert [call[0] for call in calls] == ["create"]

    def test_a_dataset_of_a_deleted_source_is_taken_over(self, harvester):
        organization = self.organization("org-a")
        source_a, source_b = self.source_in(organization, "a"), self.source_in(organization, "b")
        package_b = self.package("was-b", organization)
        _current_object(source_b, DATASET, package_b)
        source_b.active = False
        source_b.save()

        calls = self.import_(harvester, self.new_object(source_a))

        assert calls == [("update", package_b.id, "was-b")]

    def test_a_dataset_of_another_organization_is_not_taken_over(self, harvester):
        organization, other = self.organization("org-a"), self.organization("org-b")
        source = self.source_in(organization, "a")
        self.package("theirs", other)

        calls = self.import_(harvester, self.new_object(source))

        assert [call[0] for call in calls] == ["create"]

    def test_a_series_is_adopted_by_a_series_only(self, harvester):
        organization = self.organization("org-a")
        source = self.source_in(organization, "a")
        dataset = self.package("a-dataset", organization)  # the same value in the guid extra, but a dataset
        series = model.Package(name="a-series", type="dataset_series", state="active", owner_org=organization.id)
        model.Session.add(series)
        series.extras["guid"] = self.GUID_VALUE
        model.Session.commit()

        calls = self.import_(harvester, self.new_object(source, guid="dataseries=" + self.GUID_VALUE))

        assert calls == [("update", series.id, "a-series")]
        assert dataset.id != series.id
