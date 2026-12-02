# SPDX-FileCopyrightText: 2023 Civity
# SPDX-FileContributor: 2024 Stichting Health-RI
#
# SPDX-License-Identifier: AGPL-3.0-only
import json
import logging

from ckan import model
from ckan.plugins import implements, toolkit

from ckanext.dcat.interfaces import IDCATRDFHarvester
from ckanext.dcat.metadata_profiles import (
    MetadataProfileError,
    installed_rdf_profiles,
)
from ckanext.fairdatapoint.harvesters.civity_harvester import CivityHarvester
from ckanext.fairdatapoint.harvesters.config import (
    get_harvester_int_setting,
    get_harvester_setting,
)
from ckanext.fairdatapoint.harvesters.domain.fair_data_point import (
    REQUEST_TIMEOUT as FDP_REQUEST_TIMEOUT,
)
from ckanext.fairdatapoint.harvesters.domain.fair_data_point_record_provider import (
    FairDataPointRecordProvider,
)
from ckanext.fairdatapoint.harvesters.domain.identifier import Identifier
from ckanext.fairdatapoint.harvesters.domain.fair_data_point_record_to_package_converter import (
    FairDataPointRecordToPackageConverter,
)
from ckanext.fairdatapoint.harvesters.metadata_profile import resolve_fdp_profile
from ckanext.fairdatapoint.run_scope import start_run

PROFILE = "profile"
HARVEST_CATALOG = "harvest_catalogs"
REQUEST_TIMEOUT = "request_timeout"
DEFAULT_REQUEST_TIMEOUT = FDP_REQUEST_TIMEOUT
# Registered by ckanext-gdi-userportal; called by name so that this extension needs no import of it.
CONFORMANCE_ACTION = "gdi_metadata_profile_conformance"

log = logging.getLogger(__name__)


class FairDataPointCivityHarvester(CivityHarvester):
    # ckanext-dcat's RDF harvester calls before_download on every IDCATRDFHarvester plugin when one of its
    # own jobs starts. The jobs of this harvester do not go through that harvester: they set the run in
    # the import stage (see CivityHarvester.import_stage), where the label caches are scoped to it.
    implements(IDCATRDFHarvester, inherit=True)

    def before_download(self, url, harvest_job):
        start_run(harvest_job.id)
        return url, []

    @staticmethod
    def _request_timeout(harvest_config_dict):
        """
        The request timeout of the source, else of the deployment.

        A value that is not an integer raises MetadataProfileError, like the rest of a configuration the stages
        cannot use: every stage reports that, where the ValueError of ``asint`` would escape it and make
        ckanext-harvest redeliver the message (fetch) or stop its gather consumer (gather).
        """
        try:
            return get_harvester_int_setting(
                harvest_config_dict, REQUEST_TIMEOUT, DEFAULT_REQUEST_TIMEOUT
            )
        except (TypeError, ValueError):
            raise MetadataProfileError(
                "The request timeout ('{0}' of the harvest source, else ckanext.fairdatapoint.{0}) "
                "must be an integer".format(REQUEST_TIMEOUT)
            )

    def setup_record_provider(self, harvest_url, harvest_config_dict):
        # The catalog setting can be set on CKAN level and overridden in the harvest source config
        harvest_catalogs = get_harvester_setting(
            harvest_config_dict, HARVEST_CATALOG, False
        )
        request_timeout = self._request_timeout(harvest_config_dict)

        self.record_provider = FairDataPointRecordProvider(
            harvest_url,
            harvest_catalogs,
            request_timeout=request_timeout,
        )

    def validate_config(self, config):
        """Called when a harvest source is saved; any exception rejects the config with its message."""
        if not config:
            config_dict = {}
        else:
            try:
                config_dict = json.loads(config)
            except ValueError as error:
                raise ValueError("The configuration is not valid JSON: {0}".format(error))
            if not isinstance(config_dict, dict):
                raise ValueError("The configuration must be a JSON object")

        # The profile and the request timeout are validated here; the other keys keep being read leniently.
        resolve_fdp_profile(config_dict, toolkit.config, installed_rdf_profiles())
        self._request_timeout(config_dict)

        return config

    def gather_stage(self, harvest_job):
        source = harvest_job.source
        try:
            # Against the installed profiles too: one that is not installed would otherwise pass here
            # and fail on every dataset in the import stage, after a fetch of each from the FDP.
            config_dict = self._get_harvest_config(source.config)
            resolved = self._resolve_profile(config_dict, installed_rdf_profiles())
            # The record provider is set up from the same configuration in the gather stage proper, which
            # raises for a timeout that is not an integer: check it here, where the error is reported.
            self._request_timeout(config_dict)
        except MetadataProfileError as error:
            # No fallback to the main profile: it would change the shape of the data unnoticed. Fail
            # the job through a gather error: raising would stop ckanext-harvest's gather consumer.
            self._save_gather_error(
                "Harvest source {0} cannot be harvested: {1}".format(source.id, error),
                harvest_job,
            )
            return None

        log.info(
            "Harvest job %s of source %s uses %s",
            harvest_job.id,
            source.id,
            resolved.describe(),
        )

        return super().gather_stage(harvest_job)

    def setup_record_to_package_converter(self, harvest_url, harvest_config_dict):
        # The chain as ckanext-dcat resolved it, also for a raw `profile` of the source: that is split on
        # commas as well as spaces, which the converter would not do with the string as written.
        resolved = self._resolve_profile(harvest_config_dict)

        self.record_to_package_converter = FairDataPointRecordToPackageConverter(resolved.rdf_profiles)

    def import_stage(self, harvest_object):
        outcome = super().import_stage(harvest_object)
        if outcome is True:
            self._warn_when_not_conformant(harvest_object)
        return outcome

    def _warn_when_not_conformant(self, harvest_object):
        """
        Say in the harvest log which metadata profile the dataset just stored falls short of.

        The profile is the one the source selected (or the deployment's main one), and the
        answer is computed by the ``gdi_userportal`` extension when that is installed. It is
        information only: it never blocks the import and never fails it.
        """
        try:
            if (
                self._get_object_extra(harvest_object, "status") == "delete"
                or Identifier(harvest_object.guid).get_id_type() != "dataset"
            ):
                return
            if not harvest_object.package_id:
                log.warning(
                    "The conformance of harvest object %s was not checked: it names no dataset",
                    harvest_object.id,
                )
                return
            profile = self._resolve_profile(self._get_harvest_config(harvest_object.source.config)).name
            if not profile:  # a raw RDF chain names no profile to hold the dataset to
                return
            try:
                action = toolkit.get_action(CONFORMANCE_ACTION)
            except KeyError:  # the extension that computes conformance is not installed
                log.debug("No action %s: the conformance of the datasets is not reported", CONFORMANCE_ACTION)
                return
            result = action(
                {"ignore_auth": True, "user": self._get_user_name()}, {"id": harvest_object.package_id}
            )
            profiles = result.get("profiles") or {}
            if profile not in profiles:
                # Not "conformant": the action does not know the profile the source asks for
                log.warning(
                    "The conformance of dataset %s (harvest object %s) was not checked: %s does not"
                    " report metadata profile '%s'",
                    harvest_object.package_id,
                    harvest_object.id,
                    CONFORMANCE_ACTION,
                    profile,
                )
                return
            outcome = profiles[profile]
            if not outcome["conformant"]:
                shortfall = ", ".join(item["property"] for item in outcome["missing"]) or outcome.get("reason")
                log.warning(
                    "Dataset %s (harvest object %s) does not conform to metadata profile '%s'"
                    " at access layer %s: %s",
                    harvest_object.package_id,
                    harvest_object.id,
                    profile,
                    result.get("access_layer") or "unknown",
                    shortfall,
                )
        except Exception as error:  # the dataset is already stored; this is only a notice
            # The import committed already. A failed query must not leave the shared session
            # needing a rollback, because the harvester updates its harvest object next.
            try:
                model.Session.rollback()
            except Exception as rollback_error:  # the database itself is the problem: still only a notice
                log.warning("Rolling back after the conformance check failed too: %s", rollback_error)
            log.warning(
                "Could not compute the conformance of the dataset of harvest object %s: %s",
                harvest_object.id,
                error,
            )

    @staticmethod
    def _resolve_profile(harvest_config_dict, installed=None):
        return resolve_fdp_profile(harvest_config_dict, toolkit.config, installed)

    @staticmethod
    def info():
        return {
            "name": "fair_data_point_harvester",
            "title": "FAIR data point harvester",
            "description": "Harvester for end points implementing the FAIR data point protocol",
        }
