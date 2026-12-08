# SPDX-FileCopyrightText: 2024 Stichting Health-RI
#
# SPDX-License-Identifier: AGPL-3.0-only
from __future__ import annotations

import ipaddress
import logging
import re
import socket
from typing import Callable, Sequence

import requests
from rdflib import RDFS, SDO, SKOS, Graph, Literal, URIRef
from urllib.parse import urljoin, urlparse
from ckanext.fairdatapoint.harvesters.config import get_bioportal_api_key
from ckanext.fairdatapoint.languages import language_code, resolve_languages
from ckanext.fairdatapoint.run_scope import run_store

log = logging.getLogger(__name__)


# Default language for a label if it is not defined (Literal without language tag)
DEFAULT_LABEL_LANG = "en"
# URIs that could not be loaded and are not tried again. Per harvest job (see `run_scope`), so
# it is dropped with the job; only when no harvest job is known this set, which lives as long
# as the process, is used.
SKIP_URIS: set[str] = set()
SKIP_URIS_STORE = "skip_uris"
# URIs that could not be loaded for a reason that may be gone next time (see `_is_transient`), per harvest job: a
# host that hangs costs one timeout per job, not one per dataset. Without a job the resolver remembers them for the
# dataset it works on; never in the process-wide set, which would keep a blip until the consumer restarts.
UNREACHABLE_URIS_STORE = "unreachable_uris"
# A label is best effort: a host that does not answer is given up on soon. (connect, read) in seconds
REQUEST_TIMEOUT = (5, 10)
MAX_REDIRECTS = 5
REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)


class UnsafeUriError(ValueError):
    """A URI that label resolution must not request"""


class _Transient:
    """What a loader returns when the request failed in a way that says nothing about the label

    Falsy like a failed load (`False` is the source not having the label), so a caller that only asks
    whether the graph was loaded needs no change. See `_is_transient`.
    """

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "TRANSIENT"


TRANSIENT = _Transient()


def _resolve_addresses(hostname: str, port: int) -> set[str]:
    """The IP addresses a host name resolves to"""
    return {
        str(info[4][0])
        for info in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    }


def _check_public_destination(url: str) -> None:
    """Raises `UnsafeUriError` unless `url` is http(s) and only resolves to public addresses

    The URIs whose labels are resolved come from harvested records, so whoever controls a
    record controls what is requested. Without this check a record could make the harvester
    probe internal services (loopback, private networks, the cloud metadata address) and
    store what they answer as labels. Hosts are not restricted to a list, because labels are
    resolved from whichever vocabulary a source refers to.

    Parameters
    ----------
    url : str
        URL that is about to be requested
    """
    parsed_url = urlparse(url)
    hostname = parsed_url.hostname
    if parsed_url.scheme not in ("http", "https") or not hostname:
        raise UnsafeUriError(f"Not an http(s) URL with a host: {url}")

    port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    try:
        addresses = _resolve_addresses(hostname, port)
    except OSError as e:
        raise UnsafeUriError(f"Cannot resolve {hostname}: {e}") from e
    if not addresses:
        raise UnsafeUriError(f"{hostname} does not resolve to an address")

    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise UnsafeUriError(f"{hostname} resolves to {ip}, which is not a public address")


def _get_public(url: str, headers: dict[str, str]) -> requests.Response:
    """GET `url`, checking the destination of the request and of every redirect

    Parameters
    ----------
    url : str
        URL to request
    headers : dict[str, str]
        Request headers

    Returns
    -------
    requests.Response
        The response that is not a redirect

    Raises
    ------
    UnsafeUriError
        If the URL or one of its redirects goes to a destination that is not allowed,
        or there are more than `MAX_REDIRECTS` redirects
    """
    for _ in range(MAX_REDIRECTS + 1):
        _check_public_destination(url)
        response = requests.get(
            url, headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=False
        )
        location = response.headers.get("Location")
        if response.status_code not in REDIRECT_STATUS_CODES or not location:
            return response
        url = urljoin(url, location)

    raise UnsafeUriError(f"More than {MAX_REDIRECTS} redirects")

# ICD-10 codes are referenced as links into the public WHO ICD-10 browser, with the code in
# the URI fragment, e.g. http://icd.who.int/browse10/2019/en#/Y59.0
ICD10_BROWSER_BASE = "https://icd.who.int/browse10"
ICD10_URI_RE = re.compile(
    r"^https?://icd\.who\.int/browse10/(?P<release>\d{4})/(?P<lang>[a-z]{2})/?#/(?P<code>[A-Z][0-9A-Z.\-]*)$"
)
ICD10_CATEGORY_RE = re.compile(r"[A-Z]\d{2}")
ICD10_BLOCK_RANGE_RE = re.compile(r"\(([A-Z]\d{2})-([A-Z]\d{2})\)")

# DPV is published as versioned, non-content-negotiable GitHub Pages docs (the org
# also moved from w3c.github.io to w3c-cg.github.io), but every term also has a
# canonical https://w3id.org/dpv... identifier that *does* content-negotiate and
# always resolves to the current DPV release. Doc-page URIs are rewritten to their
# w3id.org equivalent so DPV terms resolve regardless of which GitHub Pages mirror
# or version a harvested source happened to reference.
DPV_DOC_HOSTS = {"w3c.github.io", "w3c-cg.github.io"}
DPV_DOC_PATH_RE = re.compile(r"^/dpv/(?P<version>[^/]+)/(?P<module>[^/]+)/?$")


def _canonicalize_dpv_uri(uri_str: str) -> str | None:
    """Rewrites a DPV GitHub Pages doc-page URI to its resolvable w3id.org URI.

    Parameters
    ----------
    uri_str : str
        URI to check and possibly rewrite

    Returns
    -------
    str | None
        The canonical https://w3id.org/dpv... URI if `uri_str` looks like a DPV
        doc-page URI (e.g. https://w3c-cg.github.io/dpv/2.1/dpv/#Term), otherwise
        None.
    """
    parsed_uri = urlparse(uri_str)
    hostname = parsed_uri.hostname
    if not hostname or hostname.lower() not in DPV_DOC_HOSTS:
        return None

    match = DPV_DOC_PATH_RE.match(parsed_uri.path)
    if not match:
        return None

    module = match.group("module")
    canonical = "https://w3id.org/dpv" if module == "dpv" else f"https://w3id.org/dpv/{module}"
    if parsed_uri.fragment:
        canonical += f"#{parsed_uri.fragment}"
    return canonical


# Wikidata has two URI forms for the same item: the page URI https://www.wikidata.org/wiki/Q123
# (what people copy from the browser) and the entity URI http://www.wikidata.org/entity/Q123,
# which is the subject of the RDF served by Special:EntityData. Labels are only found under the
# entity URI, so page URIs are rewritten to it.
WIKIDATA_HOSTS = {"wikidata.org", "www.wikidata.org"}
WIKIDATA_PAGE_PATH_RE = re.compile(r"^/wiki/(?:Property:|Lexeme:)?(?P<id>[QPL]\d+)$", re.ASCII)


def _canonicalize_wikidata_uri(uri_str: str) -> str | None:
    """Rewrites a Wikidata page URI (/wiki/Q123) to its entity URI (/entity/Q123).

    Parameters
    ----------
    uri_str : str
        URI to check and possibly rewrite

    Returns
    -------
    str | None
        The canonical http://www.wikidata.org/entity/... URI if `uri_str` is a Wikidata
        page URI of an item, property or lexeme, otherwise None (including for URIs that
        already are entity URIs).
    """
    parsed_uri = urlparse(uri_str)
    hostname = parsed_uri.hostname
    if not hostname or hostname.lower() not in WIKIDATA_HOSTS:
        return None

    match = WIKIDATA_PAGE_PATH_RE.match(parsed_uri.path)
    if not match:
        return None

    return f"http://www.wikidata.org/entity/{match.group('id')}"  # NOSONAR


# Ordered list of URI canonicalizers: pure rewrites applied, in order, before a URI
# is fetched or matched against a graph. Add an entry here when a host publishes doc
# pages that don't content-negotiate but does have a resolvable canonical URI
# elsewhere -- see `_canonicalize_dpv_uri` for the pattern to follow. The first
# canonicalizer to return a non-None result wins.
URI_CANONICALIZERS: list[Callable[[str], str | None]] = [
    _canonicalize_dpv_uri,
    _canonicalize_wikidata_uri,
]


def _skip_uris() -> set[str]:
    """The set of URIs not to try again: the one of the current harvest job if there is one"""
    run_skip_uris = run_store(SKIP_URIS_STORE, set)
    return SKIP_URIS if run_skip_uris is None else run_skip_uris


def _is_transient_status(status_code: int) -> bool:
    """Whether an HTTP status says nothing about the label: a server error, a request that timed out, a rate limit"""
    return status_code >= 500 or status_code in (408, 429)


def _is_transient(error: BaseException) -> bool:
    """Whether a failed request may succeed when it is made again, as opposed to the source not having the label

    A host that cannot be reached, a timeout and a server error say nothing about the label; a missing document
    (404), a refusal or content that is no RDF do.
    """
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return _is_transient_status(error.response.status_code)
    return isinstance(error, (requests.ConnectionError, requests.Timeout))


def _failed(error: BaseException) -> bool | _Transient:
    """What a loader returns for a request that raised: `TRANSIENT`, or `False` for a label the source does not have"""
    return TRANSIENT if _is_transient(error) else False


def _canonicalize_uri(uri_str: str) -> str:
    """Rewrites `uri_str` via the first matching entry in `URI_CANONICALIZERS`.

    Returns `uri_str` unchanged if no canonicalizer matches or if every
    canonicalizer raises (e.g. `urlparse` rejecting a malformed URI) -- callers
    can rely on this never raising, so a canonicalizer failing on odd input is
    just treated the same as "no match" rather than needing to be guarded at
    every call site.
    """
    for canonicalize in URI_CANONICALIZERS:
        try:
            canonical = canonicalize(uri_str)
        except Exception as e:
            log.warning("Error canonicalizing URI %s: %s", uri_str, str(e))
            continue
        if canonical:
            return canonical
    return uri_str


class resolvable_label_resolver:
    """Generic label resolver class

    This class implements a generic label resolver. It consists of three functions:
    1. load_graph
    2. literal_dict_from_graph
    3. load_and_translate_uri

    The functions are made for the generic case: assuming the subject URI is resolvable and will
    return an RDF document when accessed using content negotiation. This can work for some of the
    European labels (HVD themes for example) and also for Wikidata.

    Two extension points cover cases the generic loader can't handle on its own:

    - A host publishes doc pages that don't content-negotiate, but does have a resolvable
      canonical URI elsewhere (e.g. DPV's GitHub Pages docs vs. its w3id.org PURLs): add a
      rewrite function to the module-level `URI_CANONICALIZERS` list (see `_canonicalize_dpv_uri`
      for the pattern). It runs before every fetch and every graph lookup, so it only needs to be
      registered once.
    - A host needs bespoke fetching -- custom headers, authentication, a non-standard endpoint --
      rather than a simple URI rewrite (e.g. Wikidata, BioOntology): add a `_load_*_graph` method
      following the existing `_load_wikidata_graph`/`_load_bioontology_graph` pattern and register
      it in the module-level `CUSTOM_LOADERS` list.
    """

    def __init__(self) -> None:
        self.label_graph = Graph()
        # `UNREACHABLE_URIS_STORE`, for the case that there is no harvest job: this resolver lives for one dataset
        self.unreachable: set[str] = set()

    def is_unreachable(self, uri: str | URIRef) -> bool:
        """Whether loading `uri` failed in a way that says nothing about the label, so a missing label may be fetched later"""
        uri_str = _canonicalize_uri(str(uri))
        return uri_str in self.unreachable or uri_str in (run_store(UNREACHABLE_URIS_STORE, set) or ())

    def _remember_failure(self, uri_str: str, skip_uris: set[str], outcome: object) -> None:
        """A URI that did not load is not asked for again: by the harvest job, or for a transient failure also
        without one, by this resolver"""
        if outcome is not TRANSIENT:
            skip_uris.add(uri_str)
            return
        job_store = run_store(UNREACHABLE_URIS_STORE, set)
        (self.unreachable if job_store is None else job_store).add(uri_str)

    def literal_dict_from_graph(
        self, subject: str | URIRef, languages: Sequence[str] | None = None
    ) -> dict:
        """Turns a Graph into a dictionary with key: language, value: label

        This function traverses Graph g to find the labels for a given subject.
        It looks at the following namespaces in order:
            1. Schema.org name
            2. RDF-scheme label
            3. SKOS prefLabel

        All found labels and languages are stored in a dictionary. See this example for the format:
        ```
        {
          "nl": "Albus Perkamentus",
          "en": "Albus Dumbledore"
        }
        ```

        Literals without a language tag are normalized to `DEFAULT_LABEL_LANG`. A language tag is
        reduced to its primary subtag, like the languages of the catalogue are (`language_code`):
        `@nl-NL` and `@NL` are Dutch. Only the languages of the catalogue (`resolve_languages`) will
        be included; others are skipped. Of one predicate that has several labels in a language, the
        one tagged with the language itself (`@nl`) is kept over one with a region (`@nl-NL`); of
        labels that rank alike the one with the lowest tag and then the lowest text, so that the
        label does not depend on the order the graph is read in. A later predicate overwrites an
        earlier one.

        Parameters
        ----------
        subject : str | URIRef
            subject for which the label is to be extracted
        languages : Sequence[str], optional
            The language codes to keep, default is those of the catalogue. A caller that works on a
            whole dataset reads them once and hands them on.

        Returns
        -------
        dict
            Dictionary containing labels with language as key, localized label as value
        """
        lang_dict = dict()
        if languages is None:
            languages = resolve_languages()
        subject = URIRef(_canonicalize_uri(str(subject)))

        # I am aware the dictionary gets overwritten. I am assuming SKOS.prefLabel is the most
        # "authortive" one and therefore it will overwrite the preceding labels.
        for label_predicate in [SDO.name, RDFS.label, SKOS.prefLabel]:
            if (subject, label_predicate, None) in self.label_graph:
                # The label of this predicate per language, with what ranks it
                found: dict[str, tuple[tuple[bool, str, str], object]] = {}
                # Check if it contains label_predicate for the subject
                for x in self.label_graph.objects(
                    subject=subject,
                    predicate=label_predicate,
                ):
                    # Normalize missing language to DEFAULT_LABEL_LANG, and a regional tag to its language
                    tag = x.language or DEFAULT_LABEL_LANG
                    lang = language_code(tag)
                    # Only keep languages we explicitly support
                    if lang not in languages:
                        continue
                    # The plain tag first, then the lowest tag, then the lowest label: the label does not
                    # depend on the order the graph hands its triples over in
                    rank = (tag.lower() != lang, tag.lower(), str(x.value))
                    if lang not in found or rank < found[lang][0]:
                        found[lang] = (rank, x.value)
                lang_dict.update({lang: value for lang, (_, value) in found.items()})

        return lang_dict

    def _load_wikidata_graph(self, uri: str) -> bool | _Transient:
        """Load RDF from Wikidata using Special:EntityData endpoint.

        Parameters
        ----------
        uri : str
            Wikidata URI (either /entity/ or /wiki/ format)

        Returns
        -------
        bool | _Transient
            True if successful, False otherwise, `TRANSIENT` if the request failed in a way that says
            nothing about the label
        """
        parsed_uri = urlparse(uri)
        entity_id = None

        if parsed_uri.path.startswith("/entity/"):
            entity_id = parsed_uri.path.split("/entity/")[-1]
        elif parsed_uri.path.startswith("/wiki/"):
            entity_id = parsed_uri.path.split("/wiki/")[-1]

        if not entity_id:
            return False

        try:
            wikidata_url = (
                f"https://www.wikidata.org/wiki/Special:EntityData/{entity_id}"
            )
            headers = {
                "Accept": "text/turtle",
                "User-Agent": "ckanext-fairdatapoint/harvester",
            }
            response = requests.get(
                wikidata_url, headers=headers, timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            self.label_graph.parse(data=response.text, format="turtle")
            return True
        except Exception as e:
            log.warning("Error loading Wikidata URI %s: %s", uri, str(e))
            return _failed(e)

    def _load_bioontology_graph(self, uri: str) -> bool | _Transient:
        """Load RDF from BioOntology API using JSON-LD format.

        Parameters
        ----------
        uri : str
            BioOntology concept URI

        Returns
        -------
        bool | _Transient
            True if successful, False otherwise, `TRANSIENT` if the request failed in a way that says
            nothing about the label
        """
        if "/ontology/" not in uri:
            log.warning("BioOntology URI does not contain '/ontology/': %s", uri)
            return False

        try:
            ontology = uri.split("/ontology/")[1].split("/")[0]
            encoded_concept = requests.utils.quote(uri, safe='')
            url = f"https://data.bioontology.org/ontologies/{ontology}/classes/{encoded_concept}"
            api_key = get_bioportal_api_key()

            if not api_key:
                log.error("BioPortal API key is not configured. Cannot fetch data from BioOntology.")
                return False

            headers = {
                "Accept": "application/json",
                "Authorization": f"apikey token={api_key}"
            }
            response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)

            if response.status_code == 200:
                self.label_graph.parse(data=response.text, format="json-ld")
                return True
            else:
                log.error("Failed to fetch BioOntology data: %s", response.status_code)
                return TRANSIENT if _is_transient_status(response.status_code) else False
        except Exception as e:
            log.warning("Error loading BioOntology URI %s: %s", uri, str(e))
            return _failed(e)

    def _icd10_get(self, release: str, lang: str, endpoint: str, concept_id: str):
        """GET an endpoint of the public WHO ICD-10 browser."""
        response = requests.get(
            f"{ICD10_BROWSER_BASE}/{release}/{lang}/{endpoint}",
            params={
                "ConceptId": concept_id,
                "useHtml": "false",
                "showAdoptedChildren": "true",
            },
            headers={"User-Agent": "ckanext-fairdatapoint/harvester"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        return response

    def _icd10_parent_id(self, release: str, lang: str, code: str) -> str | None:
        """Find the concept that lists `code` as a child in the ICD-10 browser tree.

        A subcategory (A00.1) is listed under its category (A00). A category is listed
        under the narrowest block (A00-A09) that contains it, which is read from the
        block ranges on the concept's own page.
        """
        if "." in code:
            return code.split(".")[0]
        if not ICD10_CATEGORY_RE.fullmatch(code):
            return None

        page = self._icd10_get(release, lang, "GetConcept", code).text
        blocks = [
            (first, last)
            for first, last in ICD10_BLOCK_RANGE_RE.findall(page)
            if first <= code <= last
        ]
        if not blocks:
            return None

        def span(block: tuple[str, str]) -> int:
            first, last = block
            return (ord(last[0]) * 100 + int(last[1:])) - (
                ord(first[0]) * 100 + int(first[1:])
            )

        first, last = min(blocks, key=span)
        return f"{first}-{last}"

    def _load_icd10_graph(self, uri: str) -> bool | _Transient:
        """Load the label of an ICD-10 code from the public WHO ICD-10 browser.

        ICD-10 URIs like http://icd.who.int/browse10/2019/en#/Y59.0 are links into a
        JavaScript application, so they do not content-negotiate (and the code lives in
        the fragment, which is never sent to the server). WHO's official ICD API needs
        an OAuth token, but the browser itself serves unauthenticated JSON: the
        children of a concept are listed as {"ID": "Y59.0", "label": "Y59.0 Viral
        vaccines"}. The label is taken from the parent's children.

        Parameters
        ----------
        uri : str
            ICD-10 browser URI, with the code in the fragment

        Returns
        -------
        bool | _Transient
            True if the label was added, False otherwise, `TRANSIENT` if the request failed in a way that
            says nothing about the label
        """
        match = ICD10_URI_RE.match(uri)
        if not match:
            return False

        release, lang, code = match["release"], match["lang"], match["code"]
        try:
            parent_id = self._icd10_parent_id(release, lang, code)
            if not parent_id:
                return False

            children = self._icd10_get(
                release, lang, "JsonGetChildrenConcepts", parent_id
            ).json()
            for child in children:
                if child.get("ID") == code:
                    label = str(child.get("label", ""))
                    # The browser prefixes the label with the code itself
                    label = label.removeprefix(f"{code} ").strip()
                    if label:
                        self.label_graph.add(
                            (URIRef(uri), RDFS.label, Literal(label, lang=lang))
                        )
                        return True
            return False
        except Exception as e:
            log.warning("Error loading ICD-10 URI %s: %s", uri, str(e))
            return _failed(e)

    def _load_generic_graph(self, uri: str) -> bool | _Transient:
        """Load RDF from a generic HTTP URI with format negotiation.

        Attempts parsing with multiple formats: default (auto-detect),
        XML, and Turtle.

        Parameters
        ----------
        uri : str
            HTTP URI to load

        Returns
        -------
        bool | _Transient
            True if successful, False otherwise, `TRANSIENT` if the request failed in a way that says
            nothing about the label
        """
        try:
            headers = {
                "Accept": (
                    "text/turtle, "
                    "application/ld+json, "
                    "application/rdf+xml;q=0.9, "
                    "application/n-triples;q=0.8, "
                    "*/*;q=0.1"
                )
            }
            response = _get_public(uri, headers)
            response.raise_for_status()

            # Try parsing with multiple formats
            for fmt in [None, "xml", "turtle", "json-ld"]:
                try:
                    if fmt:
                        self.label_graph.parse(data=response.text, format=fmt)
                    else:
                        self.label_graph.parse(data=response.text)
                    return True
                except Exception:
                    continue

            log.warning("Failed to parse URI %s with any format", uri)
            return False
        except Exception as e:
            log.warning("Error fetching URI %s: %s", uri, str(e))
            return _failed(e)

    def load_graph(self, uri: str | URIRef, empty_graph: bool = False) -> Graph:
        """Load RDF graph from a URI using appropriate method based on domain.

        Parameters
        ----------
        uri : str | URIRef
            URI of graph to load
        empty_graph : bool, optional
            Empty current graph when loading, by default False

        Returns
        -------
        Graph
            Loaded Graph
        """
        uri_str = _canonicalize_uri(str(uri))
        skip_uris = _skip_uris()

        if uri_str in skip_uris or self.is_unreachable(uri_str):
            return self.label_graph

        if empty_graph:
            del self.label_graph
            self.label_graph = Graph()

        try:
            loader = self._load_generic_graph  # unless a custom loader matches, which is then the only one tried
            for matches, loader_name in CUSTOM_LOADERS:
                if matches(uri_str):
                    loader = getattr(self, loader_name)
                    break

            outcome = loader(uri_str)
            if not outcome:
                self._remember_failure(uri_str, skip_uris, outcome)

        except Exception as e:
            log.warning("Error loading graph from %s: %s", uri_str, str(e))
            self._remember_failure(uri_str, skip_uris, _failed(e))
        return self.label_graph

    def load_and_translate_uri(
        self, subject_uri: str | URIRef, languages: Sequence[str] | None = None
    ) -> list[dict[str, str]]:
        """Loads the RDF graph for a given subject, extracts labels

        Parameters
        ----------
        subject_uri : str | URIRef
            Subject URI that the labels need to be extracted for
        languages : Sequence[str], optional
            The language codes to keep, default is those of the catalogue (see `literal_dict_from_graph`)

        Returns
        -------
        list[dict[str, str]]
            List of dictionaries in the format of CKAN function `term_translation_update_many`
        """
        # `load_graph` and `literal_dict_from_graph` each canonicalize `subject_uri`
        # internally (see `_canonicalize_uri`), so translations still get stored
        # against the original, un-rewritten `subject_uri` below -- matching
        # whatever URI the harvested data actually references.
        self.load_graph(subject_uri)
        # literal_dict_from_graph keeps the languages asked for (the catalogue's when none are given) only
        translation_dict = self.literal_dict_from_graph(subject_uri, languages)
        ckan_translation_list = []

        """
        Now turn the dictionary into CKAN format
        It should be as follows:

        Parameters:
        term (string) - the term to be translated, in the original language, e.g. 'romantic novel'
        term_translation (string) - the translation of the term, e.g. 'Liebesroman'
        lang_code (string) - the language code of the translation, e.g. 'de'
        """
        for language, label in translation_dict.items():
            ckan_translation_list.append(
                {
                    "term": str(subject_uri),
                    "term_translation": label,
                    "lang_code": language,
                }
            )

        return ckan_translation_list


# Ordered list of custom loaders: (matcher, loader method name) pairs for hosts that
# need bespoke fetching (custom headers, auth, a non-standard endpoint) rather than a
# simple URI rewrite. `load_graph` calls the loader method of the first matching
# entry instead of falling back to `_load_generic_graph`. Method names are looked up
# via `getattr` at call time so this can be declared right after the class body.
CUSTOM_LOADERS: list[tuple[Callable[[str], bool], str]] = [
    (
        lambda uri: urlparse(uri).netloc in {"wikidata.org", "www.wikidata.org"},
        "_load_wikidata_graph",
    ),
    (
        lambda uri: bool(re.search(r"bioontology\.org", uri, re.IGNORECASE)),
        "_load_bioontology_graph",
    ),
    (
        lambda uri: bool(ICD10_URI_RE.match(uri)),
        "_load_icd10_graph",
    ),
]
