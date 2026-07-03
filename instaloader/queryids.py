"""Runtime resolution and auto-healing of Instagram persisted-query identifiers.

Instagram's private GraphQL API addresses each query by a rotating ``doc_id`` and
requires a set of boolean ``__relay_internal__pv__<Provider>relayprovider``
variables. Instagram changes these without notice; when they go stale the API
answers ``400 Bad Request`` with ``{"message": "invalid request", "errors":
[{"message": "execution error"}], "status": "fail"}`` and the affected query
breaks.

This module discovers the current ``doc_id`` and required providers for a query
by scraping Instagram's public JavaScript bundles, so a rotation can self-repair
at runtime instead of requiring a code change and release.

**Safety:** a scraped ``doc_id`` is only adopted after the retried request has
been validated by the caller (see :meth:`DocIdResolver.commit`). Instagram
occasionally changes a query's *variable contract* alongside its ``doc_id``; in
that case a blind swap would return an empty/garbage response. Validation makes
healing fall back to the original error instead, so it is never worse than a
static ``doc_id``.
"""

import json
import os
import re
import threading
import time
from typing import Dict, NamedTuple, Optional, Tuple

import requests


class QueryArtifact(NamedTuple):
    """A persisted query's ``doc_id`` and its required relay providers.

    :param doc_id: Instagram persisted-query identifier.
    :param provider_names: Required providers in dotted form as scraped from the
        bundle, e.g. ``"PolarisWebSchoolsEnabled.relayprovider"``.
    """

    doc_id: str
    provider_names: Tuple[str, ...]


# Boolean values we send for known providers. The server accepts our chosen
# booleans as long as every required provider key is present; only *new* unknown
# providers (defaulting to False) are the failure cause. Seeded from the values
# known to work at release time.
KNOWN_PROVIDER_DEFAULTS: Dict[str, bool] = {
    "PolarisCannesGuardianExperienceEnabled.relayprovider": True,
    "PolarisCASB976ProfileEnabled.relayprovider": False,
    "PolarisWebSchoolsEnabled.relayprovider": False,
    "PolarisRepostsConsumptionEnabled.relayprovider": False,
    "PolarisFeedShareMenu.relayprovider": False,
}


# Fallback used whenever the scraped cache lacks an entry: the doc_ids and
# providers known to work at release time. The name keys must match the relay
# operation names Instagram uses in its bundles for a query to be auto-healable;
# where the real operation name is uncertain the query simply never heals and
# falls back to these values (no worse than a purely static doc_id).
DEFAULT_REGISTRY: Dict[str, QueryArtifact] = {
    "PolarisProfilePageContentQuery": QueryArtifact(
        "26672929172408668",
        (
            "PolarisCannesGuardianExperienceEnabled.relayprovider",
            "PolarisCASB976ProfileEnabled.relayprovider",
            "PolarisWebSchoolsEnabled.relayprovider",
            "PolarisRepostsConsumptionEnabled.relayprovider",
        ),
    ),
    "PolarisPostRootQuery": QueryArtifact("8845758582119845", ()),
    "PolarisSearchBoxQuery": QueryArtifact("26347858941511777", ()),
    "PolarisProfilePostsQuery": QueryArtifact(
        "7898261790222653", ("PolarisFeedShareMenu.relayprovider",)
    ),
    "PolarisOwnerToTimelineMediaLoggedOutQuery": QueryArtifact(
        "7950326061742207", ("PolarisFeedShareMenu.relayprovider",)
    ),
    "PolarisProfileReelsTabContentQuery": QueryArtifact(
        "7845543455542541", ("PolarisFeedShareMenu.relayprovider",)
    ),
}


# Page whose bundles are scraped to discover current artifacts. A logged-in or
# anonymous fetch of a public profile serves the Polaris profile query bundles.
DEFAULT_DISCOVERY_URL = "https://www.instagram.com/instagram/"
DISCOVERY_URL_FOR: Dict[str, str] = {}


_OPERATION_RE = re.compile(r'__d\("([A-Za-z0-9_]+)_instagramRelayOperation",\[\],')
_EXPORTS_RE = re.compile(r'\.exports\s*=\s*"(\d+)"')
_GRAPHQL_MODULE_RE = re.compile(r'__d\("([A-Za-z0-9_]+)\.graphql",\[([^\]]*)\]')
_PROVIDER_RE = re.compile(r'"([A-Za-z0-9_]+\.relayprovider)"')
_BUNDLE_URL_RE = re.compile(r'https://static\.cdninstagram\.com/rsrc\.php/[^\s"\'<>]+\.js')

_EXPORTS_WINDOW = 400
_MAX_BUNDLES = 40
_MIN_REFRESH_INTERVAL = 60.0
_CACHE_VERSION = 1


def extract_doc_ids(bundle_text: str) -> Dict[str, str]:
    """Return a ``{query_name: doc_id}`` map parsed from one JS bundle.

    Each persisted query defines its id in a module of the form
    ``__d("<Name>_instagramRelayOperation",[],(function(...){...a.exports="<digits>"}),null)``.
    The id is located by a bounded window search after the module start, which is
    more robust to minifier variance than a single monolithic regex.
    """
    result: Dict[str, str] = {}
    for match in _OPERATION_RE.finditer(bundle_text):
        window = bundle_text[match.end():match.end() + _EXPORTS_WINDOW]
        exports = _EXPORTS_RE.search(window)
        if exports is not None:
            result.setdefault(match.group(1), exports.group(1))
    return result


def extract_providers(bundle_text: str) -> Dict[str, Tuple[str, ...]]:
    """Return a ``{query_name: (provider, ...)}`` map parsed from one JS bundle.

    A query's required providers are the ``*.relayprovider`` entries in the
    dependency array of its ``__d("<Name>.graphql",[...])`` module.
    """
    result: Dict[str, Tuple[str, ...]] = {}
    for match in _GRAPHQL_MODULE_RE.finditer(bundle_text):
        providers = tuple(p.group(1) for p in _PROVIDER_RE.finditer(match.group(2)))
        result.setdefault(match.group(1), providers)
    return result


def parse_bundle(bundle_text: str) -> Dict[str, QueryArtifact]:
    """Parse a single bundle's text into ``{query_name: QueryArtifact}``.

    A query is recorded only if its doc_id is found. Providers default to the
    scraped set, else the baked-in default for that name, else empty.
    """
    doc_ids = extract_doc_ids(bundle_text)
    providers = extract_providers(bundle_text)
    return _join(doc_ids, providers)


def _join(doc_ids: Dict[str, str], providers: Dict[str, Tuple[str, ...]]) -> Dict[str, QueryArtifact]:
    artifacts: Dict[str, QueryArtifact] = {}
    for name, doc_id in doc_ids.items():
        if name in providers:
            provider_names = providers[name]
        elif name in DEFAULT_REGISTRY:
            provider_names = DEFAULT_REGISTRY[name].provider_names
        else:
            provider_names = ()
        artifacts[name] = QueryArtifact(doc_id, provider_names)
    return artifacts


def build_provider_variables(provider_names: Tuple[str, ...]) -> Dict[str, bool]:
    """Build the ``__relay_internal__pv__...`` variables for a provider set.

    The dotted provider name maps to a variable key by removing the dot, e.g.
    ``"PolarisWebSchoolsEnabled.relayprovider"`` becomes
    ``"__relay_internal__pv__PolarisWebSchoolsEnabledrelayprovider"``. Unknown
    providers default to ``False``.
    """
    return {
        "__relay_internal__pv__" + name.replace(".", ""): KNOWN_PROVIDER_DEFAULTS.get(name, False)
        for name in provider_names
    }


def is_stale_query_error(exc: Exception) -> bool:
    """True if a ``QueryReturnedBadRequestException`` signals a stale persisted query.

    Keys off the parsed response body attached at the raise site, so it does not
    depend on the human-readable message string and does not misfire on the
    page-too-long 400 handled elsewhere.
    """
    body = getattr(exc, "response_json", None)
    if not isinstance(body, dict):
        return False
    if body.get("message") == "invalid request":
        return True
    errors = body.get("errors")
    if isinstance(errors, list):
        return any(isinstance(e, dict) and e.get("message") == "execution error" for e in errors)
    return False


def _scrape_session(session: requests.Session, discovery_url: str,
                    required_name: Optional[str]) -> Dict[str, QueryArtifact]:
    """Fetch the discovery page and its bundles with one session, returning artifacts.

    Stops early once ``required_name`` has a doc_id, to avoid downloading every
    bundle. Raises on network errors (caller swallows per session).
    """
    html = session.get(discovery_url).text
    bundle_urls = list(dict.fromkeys(_BUNDLE_URL_RE.findall(html)))
    doc_ids: Dict[str, str] = {}
    providers: Dict[str, Tuple[str, ...]] = {}
    for url in bundle_urls[:_MAX_BUNDLES]:
        text = session.get(url).text
        doc_ids.update(extract_doc_ids(text))
        providers.update(extract_providers(text))
        if required_name is not None and required_name in doc_ids:
            break
    return _join(doc_ids, providers)


class DocIdResolver:
    """Resolves query names to ``doc_id``/providers, with a persistent healed cache.

    ``resolve`` returns the validated cache entry if present, else the baked-in
    default. ``scrape_candidate`` fetches a fresh artifact from Instagram's
    bundles without mutating state; ``commit`` persists an artifact only after the
    caller has validated the retried response.
    """

    def __init__(self, context, cache_path: str, enabled: bool = True):
        self._context = context
        self._cache_path = cache_path
        self._enabled = enabled
        self._lock = threading.Lock()
        self._cache: Dict[str, QueryArtifact] = {}
        self._last_refresh = 0.0
        self._load()

    def resolve(self, query_name: str) -> QueryArtifact:
        """Return the healed artifact for ``query_name`` if cached, else the default."""
        with self._lock:
            cached = self._cache.get(query_name)
        if cached is not None:
            return cached
        return DEFAULT_REGISTRY[query_name]

    def scrape_candidate(self, discovery_url: str, sessions, query_name: str) -> Optional[QueryArtifact]:
        """Scrape live bundles for a fresh ``query_name`` artifact without caching it.

        Cooldown-guarded and best-effort: returns ``None`` on cooldown, when
        disabled, on any scrape failure, or when the query is not found.
        ``sessions`` are tried in order (e.g. anonymous, then authenticated).
        """
        if not self._enabled:
            return None
        with self._lock:
            now = time.monotonic()
            if now - self._last_refresh < _MIN_REFRESH_INTERVAL:
                return None
            self._last_refresh = now
        artifacts: Dict[str, QueryArtifact] = {}
        for session in sessions:
            try:
                artifacts.update(_scrape_session(session, discovery_url, query_name))
            except Exception as exc:  # noqa: BLE001 - scrape must never mask the real API error
                self._context.error(
                    "Auto-heal: failed to scrape query ids: {}".format(exc), repeat_at_end=False
                )
                continue
            if query_name in artifacts:
                break
        if not artifacts:
            self._context.error(
                "Auto-heal: scraped Instagram bundles but found no query artifacts "
                "(bundle format may have changed).",
                repeat_at_end=False,
            )
        return artifacts.get(query_name)

    def commit(self, query_name: str, artifact: QueryArtifact) -> None:
        """Persist a validated healed artifact to the in-memory and disk cache."""
        with self._lock:
            if self._cache.get(query_name) == artifact:
                return
            self._cache[query_name] = artifact
            snapshot = dict(self._cache)
        self._save(snapshot)

    def _load(self) -> None:
        try:
            with open(self._cache_path, encoding="utf-8") as cache_file:
                data = json.load(cache_file)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
            return
        queries = data.get("queries")
        if not isinstance(queries, dict):
            return
        cache: Dict[str, QueryArtifact] = {}
        for name, entry in queries.items():
            try:
                cache[name] = QueryArtifact(str(entry["doc_id"]), tuple(entry["providers"]))
            except (KeyError, TypeError):
                continue
        self._cache = cache

    def _save(self, snapshot: Dict[str, QueryArtifact]) -> None:
        data = {
            "version": _CACHE_VERSION,
            "fetched_at": int(time.time()),
            "queries": {
                name: {"doc_id": art.doc_id, "providers": list(art.provider_names)}
                for name, art in snapshot.items()
            },
        }
        try:
            os.makedirs(os.path.dirname(self._cache_path), exist_ok=True)
            with open(self._cache_path + ".temp", "w", encoding="utf-8") as cache_file:
                json.dump(data, cache_file)
            os.replace(self._cache_path + ".temp", self._cache_path)
        except OSError as exc:
            self._context.error(
                "Auto-heal: could not persist query id cache: {}".format(exc), repeat_at_end=False
            )
