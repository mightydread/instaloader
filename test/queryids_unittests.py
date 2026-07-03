"""Unit tests for instaloader.queryids (auto-heal of rotated doc_ids). No network."""

import json
import os
import types
import unittest

from instaloader.exceptions import QueryReturnedBadRequestException
from instaloader.instaloadercontext import InstaloaderContext
from instaloader.queryids import (
    DEFAULT_REGISTRY,
    DocIdResolver,
    QueryArtifact,
    build_provider_variables,
    extract_doc_ids,
    extract_providers,
    is_stale_query_error,
    parse_bundle,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "polaris_profile_bundle.js")


def _bundle_text():
    with open(FIXTURE, encoding="utf-8") as fixture:
        return fixture.read()


class _FakeResponse:
    def __init__(self, text):
        self.text = text


class _FakeSession:
    """Serves a fixed url->text map; records fetched urls."""

    def __init__(self, pages):
        self._pages = pages
        self.fetched = []

    def get(self, url, **_kwargs):
        self.fetched.append(url)
        return _FakeResponse(self._pages.get(url, ""))


class _FakeContext:
    """Minimal stand-in for InstaloaderContext used by DocIdResolver."""

    def __init__(self):
        self.errors = []

    def error(self, msg, repeat_at_end=True):
        self.errors.append(msg)


class ParserTests(unittest.TestCase):
    def test_extract_doc_ids(self):
        doc_ids = extract_doc_ids(_bundle_text())
        self.assertEqual(doc_ids["PolarisProfilePageContentQuery"], "99900011122233344")
        # whitespace/minifier variance is tolerated
        self.assertEqual(doc_ids["PolarisProfilePostsQuery"], "88800011122233344")
        self.assertNotIn("SomethingUnrelated", doc_ids)

    def test_extract_providers(self):
        providers = extract_providers(_bundle_text())
        self.assertEqual(
            providers["PolarisProfilePageContentQuery"],
            (
                "PolarisCannesGuardianExperienceEnabled.relayprovider",
                "PolarisCASB976ProfileEnabled.relayprovider",
                "PolarisWebSchoolsEnabled.relayprovider",
                "PolarisRepostsConsumptionEnabled.relayprovider",
            ),
        )
        self.assertEqual(
            providers["PolarisProfilePostsQuery"], ("PolarisFeedShareMenu.relayprovider",)
        )

    def test_parse_bundle_joins_doc_id_and_providers(self):
        artifacts = parse_bundle(_bundle_text())
        art = artifacts["PolarisProfilePageContentQuery"]
        self.assertEqual(art.doc_id, "99900011122233344")
        self.assertIn("PolarisWebSchoolsEnabled.relayprovider", art.provider_names)
        self.assertNotIn("SomethingUnrelated", artifacts)


class ProviderVariableTests(unittest.TestCase):
    def test_dot_strip_and_known_default(self):
        self.assertEqual(
            build_provider_variables(("PolarisCannesGuardianExperienceEnabled.relayprovider",)),
            {"__relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider": True},
        )

    def test_unknown_provider_defaults_false(self):
        self.assertEqual(
            build_provider_variables(("PolarisBrandNewThing.relayprovider",)),
            {"__relay_internal__pv__PolarisBrandNewThingrelayprovider": False},
        )

    def test_empty(self):
        self.assertEqual(build_provider_variables(()), {})

    def test_matches_legacy_hardcoded_keys(self):
        # The metadata query's provider variables must reproduce the historical keys.
        variables = build_provider_variables(DEFAULT_REGISTRY["PolarisProfilePageContentQuery"].provider_names)
        self.assertEqual(
            set(variables),
            {
                "__relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider",
                "__relay_internal__pv__PolarisCASB976ProfileEnabledrelayprovider",
                "__relay_internal__pv__PolarisWebSchoolsEnabledrelayprovider",
                "__relay_internal__pv__PolarisRepostsConsumptionEnabledrelayprovider",
            },
        )
        self.assertTrue(variables["__relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider"])


class StaleErrorTests(unittest.TestCase):
    def test_invalid_request_is_stale(self):
        exc = QueryReturnedBadRequestException("x", response_json={"message": "invalid request"})
        self.assertTrue(is_stale_query_error(exc))

    def test_execution_error_is_stale(self):
        exc = QueryReturnedBadRequestException("x", response_json={"errors": [{"message": "execution error"}]})
        self.assertTrue(is_stale_query_error(exc))

    def test_other_400_not_stale(self):
        exc = QueryReturnedBadRequestException("x", response_json={"message": "feedback_required"})
        self.assertFalse(is_stale_query_error(exc))

    def test_no_body_not_stale(self):
        self.assertFalse(is_stale_query_error(QueryReturnedBadRequestException("x")))


class ResolverCacheTests(unittest.TestCase):
    def setUp(self):
        self.context = _FakeContext()
        self.tmp = os.path.join(
            os.environ.get("TEMP", "/tmp"), "instaloader_queryids_test_{}.json".format(os.getpid())
        )

    def tearDown(self):
        for path in (self.tmp, self.tmp + ".temp"):
            if os.path.exists(path):
                os.remove(path)

    def test_resolve_falls_back_to_default(self):
        resolver = DocIdResolver(self.context, self.tmp)
        self.assertEqual(
            resolver.resolve("PolarisProfilePageContentQuery"),
            DEFAULT_REGISTRY["PolarisProfilePageContentQuery"],
        )

    def test_commit_persists_and_reloads(self):
        art = QueryArtifact("13579", ("PolarisFeedShareMenu.relayprovider",))
        DocIdResolver(self.context, self.tmp).commit("PolarisProfilePostsQuery", art)
        reloaded = DocIdResolver(self.context, self.tmp)
        self.assertEqual(reloaded.resolve("PolarisProfilePostsQuery"), art)
        self.assertFalse(os.path.exists(self.tmp + ".temp"))

    def test_corrupt_cache_is_ignored(self):
        with open(self.tmp, "w", encoding="utf-8") as corrupt:
            corrupt.write("{ this is not json")
        resolver = DocIdResolver(self.context, self.tmp)
        self.assertEqual(
            resolver.resolve("PolarisProfilePageContentQuery"),
            DEFAULT_REGISTRY["PolarisProfilePageContentQuery"],
        )

    def test_scrape_candidate_and_cooldown(self):
        page = "https://www.instagram.com/instagram/"
        bundle = "https://static.cdninstagram.com/rsrc.php/v4/xy/z.js"
        session = _FakeSession({page: '<script src="{}"></script>'.format(bundle), bundle: _bundle_text()})
        resolver = DocIdResolver(self.context, self.tmp)
        candidate = resolver.scrape_candidate(page, [session], "PolarisProfilePageContentQuery")
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.doc_id, "99900011122233344")
        # second call within the cooldown window must not scrape again
        session.fetched.clear()
        self.assertIsNone(resolver.scrape_candidate(page, [session], "PolarisProfilePageContentQuery"))
        self.assertEqual(session.fetched, [])


class NamedQueryHealTests(unittest.TestCase):
    def _context(self):
        ctx = InstaloaderContext(sleep=False, quiet=True)
        return ctx

    def test_heals_and_commits_on_stale_error(self):
        ctx = self._context()
        poison = QueryArtifact("111", ())
        healed = QueryArtifact("222", ("PolarisWebSchoolsEnabled.relayprovider",))
        committed = {}
        ctx._doc_id_resolver.resolve = lambda name: poison
        ctx._doc_id_resolver.scrape_candidate = lambda url, sessions, name: healed
        ctx._doc_id_resolver.commit = lambda name, art: committed.__setitem__(name, art)

        def fake_query(doc_id, variables, referer=None):
            if doc_id == "111":
                raise QueryReturnedBadRequestException("stale", response_json={"message": "invalid request"})
            return {"data": {"user": {"id": "1"}}}

        ctx.doc_id_graphql_query = fake_query
        result = ctx.named_doc_id_graphql_query(
            "PolarisProfilePageContentQuery", {"id": "1"},
            validate=lambda d: d.get("data", {}).get("user") is not None,
        )
        self.assertEqual(result["data"]["user"]["id"], "1")
        self.assertEqual(committed["PolarisProfilePageContentQuery"], healed)

    def test_non_stale_400_not_retried(self):
        ctx = self._context()
        scraped = []
        ctx._doc_id_resolver.resolve = lambda name: QueryArtifact("111", ())
        ctx._doc_id_resolver.scrape_candidate = lambda *a, **k: scraped.append(1)

        def fake_query(doc_id, variables, referer=None):
            raise QueryReturnedBadRequestException("nope", response_json={"message": "feedback_required"})

        ctx.doc_id_graphql_query = fake_query
        with self.assertRaises(QueryReturnedBadRequestException):
            ctx.named_doc_id_graphql_query("PolarisProfilePageContentQuery", {"id": "1"})
        self.assertEqual(scraped, [])

    def test_failed_validation_falls_back_to_original_error(self):
        ctx = self._context()
        committed = {}
        ctx._doc_id_resolver.resolve = lambda name: QueryArtifact("111", ())
        ctx._doc_id_resolver.scrape_candidate = lambda url, sessions, name: QueryArtifact("222", ())
        ctx._doc_id_resolver.commit = lambda name, art: committed.__setitem__(name, art)

        def fake_query(doc_id, variables, referer=None):
            if doc_id == "111":
                raise QueryReturnedBadRequestException("stale", response_json={"message": "invalid request"})
            return {"data": {"user": None}}  # contract changed -> empty

        ctx.doc_id_graphql_query = fake_query
        with self.assertRaises(QueryReturnedBadRequestException):
            ctx.named_doc_id_graphql_query(
                "PolarisProfilePageContentQuery", {"id": "1"},
                validate=lambda d: d.get("data", {}).get("user") is not None,
            )
        self.assertEqual(committed, {})

    def test_auto_heal_disabled_propagates(self):
        ctx = InstaloaderContext(sleep=False, quiet=True, auto_heal=False)
        scraped = []
        ctx._doc_id_resolver.resolve = lambda name: QueryArtifact("111", ())
        ctx._doc_id_resolver.scrape_candidate = lambda *a, **k: scraped.append(1)

        def fake_query(doc_id, variables, referer=None):
            raise QueryReturnedBadRequestException("stale", response_json={"message": "invalid request"})

        ctx.doc_id_graphql_query = fake_query
        with self.assertRaises(QueryReturnedBadRequestException):
            ctx.named_doc_id_graphql_query("PolarisProfilePageContentQuery", {"id": "1"})
        self.assertEqual(scraped, [])


if __name__ == "__main__":
    unittest.main()
