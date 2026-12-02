"""Exercise product-generated entries through the real publisher with local services."""

import hashlib
import importlib.util
import json
from pathlib import Path
import unittest

from build import publish_candidate as release
from build.tests import test_candidate_workflow as source_fixtures


class ReleaseNotesPublicationTest(unittest.TestCase):
    def test_candidate_to_final_publication_uses_reviewed_bytes(self):
        source = source_fixtures.CandidateWorkflowTest()
        source.setUp()
        self.addCleanup(source.doCleanups)
        path = Path(__file__).resolve().parents[2] / "tools/release-publisher/scripts/tests/test_catalog.py"
        spec = importlib.util.spec_from_file_location("publisher_service_fixtures", path)
        services = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(services)
        services.CatalogTests.setUpClass()
        self.addCleanup(services.CatalogTests.tearDownClass)
        publisher = services.CatalogTests()
        publisher.setUp()
        self.addCleanup(publisher.doCleanups)

        source.publish()
        candidate = release.catalog_context(source.github, source.registry,
                                             "v1.2.3-candidate.123.1", source_fixtures.SOURCE,
                                             source.directory, notes_root=source.directory)
        candidate_entry = json.loads(candidate["entry_json"])
        publisher.publish(candidate_entry, notes=None)
        self.assertNotIn("release_notes", json.loads(publisher.get(publisher.key))["releases"][0])

        release.promote(source.github, source.registry, 42, source.directory, notes_root=source.directory)
        final = release.catalog_context(source.github, source.registry, "v1.2.3",
                                         source_fixtures.SOURCE, source.directory,
                                         notes_root=source.directory)
        entry = json.loads(final["entry_json"])
        notes = (source.directory / final["notes_file"]).read_bytes()
        publisher.publish(entry, notes=notes)
        catalog = publisher.get(publisher.key)
        published, retained = json.loads(catalog)["releases"]
        self.assertEqual(published["tags"], ["release"])
        self.assertEqual(retained["tags"], ["rc"])
        self.assertEqual(published["digest"], candidate_entry["digest"])
        self.assertEqual(published["contract_package_version"], candidate_entry["contract_package_version"])
        self.assertEqual(published["release_notes"]["sha256"], hashlib.sha256(notes).hexdigest())
        self.assertEqual(publisher.get(published["release_notes"]["url"].lstrip("/")), notes)
        self.assertEqual(source.github.releases["v1.2.3"]["body"].encode(), notes)
        publisher.publish(entry, notes=notes)
        self.assertEqual(publisher.get(publisher.key), catalog)
        publisher.publish(entry, notes=b"Changed after release", success=False)
        self.assertEqual(publisher.get(publisher.key), catalog)
