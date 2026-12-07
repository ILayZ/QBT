"""Exercise publication, migrations and collection against isolated PostgreSQL schemas."""

import hashlib
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
from uuid import uuid4

import boto3
import psycopg
import pytest
from botocore.auth import get_current_datetime
from botocore.response import StreamingBody
from botocore.stub import Stubber
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.errors import RaiseException
from psycopg.types.json import Jsonb

import object_storage as storage
from manage_objects import collect, migrate
from projects import token_digest
from shared import LOCAL_PROJECT_ID, connect, database_pool, initialize
from shared import STANDARD_ARTIFACTS as ARTIFACTS
from worker import Settings, claim, finish, process

DAY = timedelta(days=1)


class MemoryStore:
    def __init__(self):
        self.objects = {}
        self.timestamps = {}
        self.age = 2 * DAY
        self.signed = []
        self.after_put = None
        self.after_list = None
        self.corrupt = False

    def put(self, key, content, media_type, attachment=None):
        if key in self.objects:
            raise storage.StorageError("Object already exists")
        self.objects[key] = content
        self.timestamps[key] = datetime.now(timezone.utc) - self.age
        if self.after_put:
            self.after_put(key)

    def read(self, reference):
        if reference.key not in self.objects:
            raise storage.StorageError("Missing object")
        content = self.objects[reference.key]
        storage.verify(b"?" * len(content) if self.corrupt else content, reference)
        return content

    def signed_url(self, key):
        self.signed.append(key)
        return f"https://storage.example/{key}"

    def older_keys(self, prefix, cutoff):
        candidates = [key for key, time in self.timestamps.items() if time < cutoff]
        if self.after_list:
            self.after_list()
        yield from candidates

    def delete(self, key):
        self.objects.pop(key)
        self.timestamps.pop(key)


@pytest.mark.db
class StorageDatabaseTest(unittest.TestCase):
    def setUp(self):
        # api runs the CLI on import; deferring it keeps collection free of a built binary.
        from api import BUILD, app

        self.api_build, self.app = BUILD, app
        dsn = os.environ["DATABASE_URL"]
        schema = "test_objects_" + uuid4().hex
        with connect(autocommit=True) as db:
            db.execute(f"CREATE SCHEMA {schema}")

        def drop_schema():
            with psycopg.connect(dsn, autocommit=True) as db:
                db.execute(f"DROP SCHEMA {schema} CASCADE")

        self.addCleanup(drop_schema)
        env = {"DATABASE_URL": make_conninfo(dsn, options=f"-c search_path={schema}"), "QBT_SHARED_ACCESS": "0",
               "QBT_ALLOWED_HOSTS": "testserver"}
        self.enterContext(patch.dict(os.environ, env))
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MemoryStore()
        self.enterContext(patch.object(storage, "configured_store", return_value=self.store))
        self.build = uuid4().hex
        initialize()

    def seed(self, state="queued", project_id=LOCAL_PROJECT_ID, content=b"historical data"):
        run_id = uuid4()
        dataset_id = hashlib.sha256(content).hexdigest()
        with connect() as db:
            db.execute("""
                INSERT INTO qbt_datasets (id, project_id, csv) VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
            """, (dataset_id, project_id, content))
            db.execute("""
                INSERT INTO qbt_runs (id, project_id, dataset, options, build, state)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (run_id, project_id, dataset_id, Jsonb({}), self.build, state))
        return run_id, dataset_id

    def write_outputs(self, label="output"):
        for name in ARTIFACTS:
            (self.work / name).write_bytes(f"{label} {name}".encode())

    @staticmethod
    def results(run_id):
        with connect() as db:
            return db.execute("""
                SELECT name, content, object_key FROM qbt_artifacts WHERE run_id = %s ORDER BY name
            """, (run_id,)).fetchall()

    @staticmethod
    def state(run_id):
        with connect() as db:
            return db.execute("SELECT state FROM qbt_runs WHERE id = %s", (run_id,)).fetchone()["state"]

    def test_publication_and_lease_renewal_share_the_two_connection_worker_pool(self):
        run_id, _ = self.seed()
        self.write_outputs()
        attempt = claim(self.build, 30)
        with patch.dict(os.environ, QBT_DB_POOL_MIN="1", QBT_DB_POOL_WAIT_SECONDS="2"):
            os.environ.pop("QBT_DB_POOL_MAX", None)
            with database_pool(default_max=2, connect_timeout=5, required_capacity=2) as pool:
                before = pool.get_stats()
                self.assertEqual(before["connections_num"], 1)
                self.assertTrue(finish(attempt, self.work, settings=Settings()))
                after = pool.get_stats()
                self.assertEqual(after["connections_num"], 2)
                self.assertEqual(after["requests_num"] - before.get("requests_num", 0), 1 + len(ARTIFACTS))

        self.assertEqual(self.state(run_id), "succeeded")
        self.assertEqual({row["name"] for row in self.results(run_id)}, set(ARTIFACTS))

    def test_uploaded_artifacts_are_invisible_when_the_commit_fails(self):
        run_id, _ = self.seed()
        self.write_outputs()
        attempt = claim(self.build, 30)
        with connect() as db:
            db.execute("""
                CREATE FUNCTION fail_publish() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'forced commit failure'; END
                $$;
                CREATE CONSTRAINT TRIGGER fail_publish AFTER INSERT ON qbt_artifacts
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail_publish()
            """)
        with self.assertRaisesRegex(RaiseException, "forced commit failure"):
            finish(attempt, self.work)
        self.assertEqual(self.state(run_id), "running")
        self.assertEqual(self.results(run_id), [])
        abandoned = set(self.store.objects)
        self.assertEqual(len(abandoned), len(ARTIFACTS))

        with connect() as db:
            db.execute("DROP TRIGGER fail_publish ON qbt_artifacts")
        self.assertTrue(finish(attempt, self.work))
        live = {row["object_key"] for row in self.results(run_id)}
        self.assertEqual(len(live), len(ARTIFACTS))
        self.assertFalse(abandoned & live)
        self.assertEqual(collect(self.store, DAY), len(abandoned))
        self.assertEqual(set(self.store.objects), live)

    def test_failed_upload_leaves_no_partial_results(self):
        run_id, _ = self.seed()
        attempt = claim(self.build, 30)
        self.write_outputs()

        def fail_after_put(_key):
            if len(self.store.objects) == 2:
                raise storage.StorageError("upload response was lost")

        self.store.after_put = fail_after_put
        with self.assertRaisesRegex(storage.StorageError, "response was lost"):
            finish(attempt, self.work)
        self.assertEqual(self.state(run_id), "running")
        self.assertEqual(self.results(run_id), [])
        self.assertEqual(collect(self.store, DAY), 2)

    def test_takeover_during_upload_fences_the_stale_attempt(self):
        run_id, _ = self.seed()
        stale = claim(self.build, 30)
        self.write_outputs("old")
        replacements = []

        def takeover(_key):
            self.store.after_put = None
            with connect() as db:
                db.execute("UPDATE qbt_runs SET expires_at = clock_timestamp() WHERE id = %s", (run_id,))
            replacements.append(claim(self.build, 30))

        self.store.after_put = takeover
        self.assertFalse(finish(stale, self.work))
        self.assertEqual(self.results(run_id), [])
        replacement, = replacements
        self.assertNotEqual(stale["attempt"], replacement["attempt"])
        self.write_outputs("new")
        self.assertTrue(finish(replacement, self.work))
        for row in self.results(run_id):
            self.assertIn(f"/{replacement['attempt']}/", row["object_key"])
            self.assertEqual(self.store.objects[row["object_key"]], f"new {row['name']}".encode())
        self.assertEqual(collect(self.store, DAY), len(ARTIFACTS))

    def test_cancellation_during_upload_never_publishes(self):
        run_id, _ = self.seed()
        attempt = claim(self.build, 30)
        self.write_outputs()

        def cancel(_key):
            self.store.after_put = None
            with TestClient(self.app) as client:
                response = client.post(f"/v1/runs/{run_id}/cancel", headers={"X-QBT-Request": "1"})
                self.assertEqual(response.status_code, 200, response.text)

        self.store.after_put = cancel
        self.assertFalse(finish(attempt, self.work))
        self.assertEqual(self.state(run_id), "cancelled")
        self.assertEqual(self.results(run_id), [])

    def test_collection_skips_active_uploads_and_rechecks_after_publication(self):
        run_id, _ = self.seed()
        attempt = claim(self.build, 30)
        self.write_outputs()
        with connect() as db:
            prefix = storage.namespace(db)
            abandoned = storage.dataset_key(db, LOCAL_PROJECT_ID, "a" * 64)
            young = storage.dataset_key(db, LOCAL_PROJECT_ID, "b" * 64)
        foreign = abandoned.replace(prefix, f"qbt/{uuid4()}/", 1)
        unknown = prefix + "unmanaged"
        for key in (abandoned, young, foreign, unknown):
            self.store.put(key, b"x", "text/plain")
        self.store.timestamps[young] = datetime.now(timezone.utc)

        upload_started = Event()
        resume_publication = Event()

        def pause_upload(_key):
            self.store.after_put = None
            upload_started.set()
            if not resume_publication.wait(10):
                raise AssertionError("Publication test timed out")

        self.store.after_put = pause_upload
        with ThreadPoolExecutor(max_workers=1) as pool:
            published = pool.submit(finish, attempt, self.work)
            try:
                self.assertTrue(upload_started.wait(10))
                self.assertEqual(collect(self.store, DAY), 1)
                self.assertEqual(self.results(run_id), [])
                candidates = set(self.store.objects) - {young, foreign, unknown}
                self.assertEqual(len(candidates), 1)

                def publish_after_inventory():
                    resume_publication.set()
                    self.assertTrue(published.result(timeout=10))

                self.store.after_list = publish_after_inventory
                self.assertEqual(collect(self.store, DAY), 0)
            finally:
                resume_publication.set()

        live = {row["object_key"] for row in self.results(run_id)}
        self.assertLessEqual(candidates, live)
        self.assertEqual(set(self.store.objects), live | {young, foreign, unknown})

    def test_migration_resumes_after_failed_readback_and_keeps_legacy_readable(self):
        run_id, dataset_id = self.seed("succeeded")
        with connect() as db:
            db.execute("INSERT INTO qbt_artifacts (run_id, name, content) VALUES (%s, 'summary.json', %s)",
                       (run_id, b'{"historical": true}'))
        self.assertEqual(migrate(self.store, 1), (1, 0))
        with connect() as db:
            migrated = db.execute(f"""
                SELECT csv, {storage.REFERENCE_FIELDS} FROM qbt_datasets WHERE id = %s
            """, (dataset_id,)).fetchone()
        self.assertIsNone(migrated["csv"])
        self.assertEqual(storage.read_content(migrated, "csv"), b"historical data")

        url = f"/v1/runs/{run_id}/artifacts/summary.json"
        with TestClient(self.app) as client:
            self.store.corrupt = True
            with self.assertRaisesRegex(storage.StorageError, "checksum"):
                migrate(self.store, 10)
            self.assertIsNone(self.results(run_id)[0]["object_key"])
            self.assertEqual(client.get(url).content, b'{"historical": true}')
            self.assertEqual(client.get(url + "?link=true").status_code, 409)
            self.store.corrupt = False
            self.assertEqual(migrate(self.store, 10), (0, 1))
            self.assertEqual(migrate(self.store, 10), (0, 0))
            self.assertEqual(client.get(url).content, b'{"historical": true}')

            artifact = self.results(run_id)[0]
            self.assertIsNone(artifact["content"])
            self.store.corrupt = True
            self.assertEqual(client.get(url).status_code, 503)
            self.store.corrupt = False
            self.store.delete(artifact["object_key"])
            self.assertEqual(client.get(url).status_code, 503)

    def test_quota_rejected_datasets_leave_only_collectable_objects(self):
        self.store.age = timedelta()
        content = (Path(__file__).with_name("fixtures") / "hourly.csv").read_bytes()
        headers = {"Content-Type": "text/csv", "X-QBT-Request": "1"}
        for count, size, status, limit in (
            (0, len(content), 409, "count limit QBT_MAX_DATASETS_PER_PROJECT=0"),
            (1, len(content) - 1, 413, f"bytes limit QBT_MAX_DATASET_BYTES_PER_PROJECT={len(content) - 1}"),
        ):
            with self.subTest(status=status), patch.dict(os.environ, QBT_MAX_DATASETS_PER_PROJECT=str(count),
                                                        QBT_MAX_DATASET_BYTES_PER_PROJECT=str(size)):
                with TestClient(self.app) as client:
                    result = client.post("/v1/datasets", content=content, headers=headers)
                self.assertEqual(result.status_code, status, result.text)
                self.assertEqual(result.json(), {"detail": f"Project dataset {limit} exceeded"})
                with connect() as db:
                    self.assertFalse(db.execute("SELECT id FROM qbt_datasets").fetchall())

        self.assertEqual(list(self.store.objects.values()), [content, content])
        self.assertEqual(collect(self.store, DAY), 0)
        for key in self.store.objects:
            self.store.timestamps[key] -= 2 * DAY
        self.assertEqual(collect(self.store, DAY), 2)
        self.assertFalse(self.store.objects)

    def post_dataset(self, content):
        headers = {"Content-Type": "text/csv", "X-QBT-Request": "1"}
        with closing(TestClient(self.app)) as client:
            return client.post("/v1/datasets", content=content, headers=headers)

    def test_collection_keeps_staged_dataset_until_publication(self):
        from datasets import stage_dataset

        content = (Path(__file__).with_name("fixtures") / "hourly.csv").read_bytes()
        staged, publish = Event(), Event()

        def wait_to_publish(*args):
            ref = stage_dataset(*args)
            staged.set()
            if not publish.wait(10):
                raise TimeoutError("Dataset publication was not resumed")
            return ref

        with patch("datasets.stage_dataset", side_effect=wait_to_publish):
            with TestClient(self.app), ThreadPoolExecutor(max_workers=1) as pool:
                uploaded = pool.submit(self.post_dataset, content)
                try:
                    self.assertTrue(staged.wait(10))
                    with connect() as db:
                        self.assertFalse(db.execute("SELECT id FROM qbt_datasets").fetchall())
                    self.assertEqual(collect(self.store, DAY), 0)
                    self.assertEqual(list(self.store.objects.values()), [content])
                finally:
                    publish.set()
                response = uploaded.result(timeout=10)
        self.assertEqual(response.status_code, 201, response.text)

        with connect() as db:
            row = db.execute(f"SELECT csv, {storage.REFERENCE_FIELDS} FROM qbt_datasets").fetchone()
            self.assertTrue(storage.object_lock(db, row["object_key"], try_lock=True))
        self.assertEqual(collect(self.store, DAY), 0)
        self.assertEqual(storage.read_content(row, "csv"), content)

    def test_failed_dataset_staging_releases_key_for_collection(self):
        content = (Path(__file__).with_name("fixtures") / "hourly.csv").read_bytes()
        self.store.corrupt = True
        with TestClient(self.app):
            response = self.post_dataset(content)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Object storage unavailable"})
        with connect() as db:
            self.assertFalse(db.execute("SELECT id FROM qbt_datasets").fetchall())
        self.assertEqual(collect(self.store, DAY), 1)
        self.assertFalse(self.store.objects)

    def test_concurrent_duplicate_datasets_keep_only_the_winning_reference(self):
        self.store.age = timedelta()
        content = (Path(__file__).with_name("fixtures") / "hourly.csv").read_bytes()
        staged = Barrier(2, timeout=10)
        self.store.after_put = lambda _key: staged.wait()
        quotas = {"QBT_MAX_DATASETS_PER_PROJECT": "1", "QBT_MAX_DATASET_BYTES_PER_PROJECT": str(len(content))}
        with patch.dict(os.environ, quotas):
            with TestClient(self.app), ThreadPoolExecutor(max_workers=2) as pool:
                uploads = [pool.submit(self.post_dataset, content) for _ in range(2)]
                first, second = [upload.result(timeout=15) for upload in uploads]
        for upload in first, second:
            self.assertEqual(upload.status_code, 201, upload.text)
        self.assertEqual(first.json(), second.json())

        with connect() as db:
            rows = db.execute(f"SELECT id, csv, {storage.REFERENCE_FIELDS} FROM qbt_datasets").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], hashlib.sha256(content).hexdigest())
        self.assertIsNone(rows[0]["csv"])
        winner = rows[0]["object_key"]
        self.assertEqual(storage.read_content(rows[0], "csv"), content)
        self.assertEqual(len(self.store.objects), 2)
        self.assertEqual(collect(self.store, DAY), 0)
        for key in self.store.objects:
            self.store.timestamps[key] -= 2 * DAY
        self.assertEqual(collect(self.store, DAY), 1)
        self.assertEqual(self.store.objects, {winner: content})
        self.assertEqual(storage.read_content(rows[0], "csv"), content)

    def test_object_backed_run_replays_the_frozen_dataset(self):
        fixture = Path(__file__).with_name("fixtures") / "hourly.csv"
        with TestClient(self.app) as client:
            upload = client.post("/v1/datasets", content=fixture.read_bytes(),
                                 headers={"Content-Type": "text/csv", "X-QBT-Request": "1"})
            self.assertEqual(upload.status_code, 201, upload.text)
            pending = client.post("/v1/runs", json={"dataset": upload.json()["id"]},
                                  headers={"X-QBT-Request": "1"})
            self.assertEqual(pending.status_code, 202, pending.text)
            process(claim(self.api_build, 30), Settings())
            url = f"/v1/runs/{pending.json()['id']}"
            original = client.get(url).json()
            self.assertEqual(original["state"], "succeeded", original)
            self.assertEqual(original["resolved_spec"]["dataset"], upload.json())
            self.assertEqual(set(original["artifacts"]), set(ARTIFACTS))
            repeated = client.post(url + "/repeat", headers={"X-QBT-Request": "1"})
            self.assertEqual(repeated.status_code, 202, repeated.text)
            process(claim(self.api_build, 30), Settings())
            replay = client.get(f"/v1/runs/{repeated.json()['id']}").json()
            self.assertEqual(replay["state"], "succeeded", replay)
            self.assertEqual(replay["resolved_spec"], original["resolved_spec"])
            for name, path in original["artifacts"].items():
                result = client.get(path)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.content, client.get(replay["artifacts"][name]).content)

    def test_signed_links_and_datasets_are_project_scoped(self):
        owner, other, other_project = uuid4(), uuid4(), uuid4()
        owner_auth = (str(owner), "A" * 43)
        other_auth = (str(other), "B" * 43)
        with connect() as db:
            db.execute("INSERT INTO qbt_accounts VALUES (%s, %s), (%s, %s)",
                       (owner, token_digest(owner_auth[1]), other, token_digest(other_auth[1])))
            db.execute("UPDATE qbt_projects SET owner_id = %s WHERE id = %s", (owner, LOCAL_PROJECT_ID))
            db.execute("INSERT INTO qbt_projects VALUES (%s, 'Other', %s)", (other_project, other))
        run_id, _ = self.seed()
        self.write_outputs()
        self.assertTrue(finish(claim(self.build, 30), self.work))
        path = f"/v1/runs/{run_id}/artifacts/summary.json"
        url = path + f"?project={LOCAL_PROJECT_ID}&link=true"
        with patch.dict(os.environ, QBT_SHARED_ACCESS="1"), TestClient(self.app) as client:
            self.assertEqual(client.get(url).status_code, 401)
            self.assertEqual(client.get(url, auth=other_auth).status_code, 404)
            self.assertEqual(client.get(path + f"?project={other_project}&link=true", auth=other_auth).status_code, 404)
            self.assertEqual(self.store.signed, [])
            response = client.get(url, auth=owner_auth)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(response.json()["expires_in"], 60)
            self.assertIn(str(LOCAL_PROJECT_ID), response.json()["url"])
            self.assertEqual(len(self.store.signed), 1)
            self.assertEqual(client.get(path + f"?project={LOCAL_PROJECT_ID}", auth=owner_auth).content,
                             b"output summary.json")

            fixture = Path(__file__).with_name("fixtures") / "hourly.csv"
            content = fixture.read_bytes()
            headers = {"Content-Type": "text/csv", "X-QBT-Request": "1"}
            datasets = []
            for project_id, auth in ((LOCAL_PROJECT_ID, owner_auth), (other_project, other_auth)):
                response = client.post(
                    f"/v1/datasets?project={project_id}", auth=auth, content=content, headers=headers,
                )
                self.assertEqual(response.status_code, 201, response.text)
                datasets.append(response.json())
            self.assertEqual(datasets[0], datasets[1])
            dataset_id = datasets[0]["id"]
            with connect() as db:
                rows = db.execute(f"""
                    SELECT project_id, csv, {storage.REFERENCE_FIELDS} FROM qbt_datasets WHERE id = %s
                """, (dataset_id,)).fetchall()
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertIn(f"/datasets/{row['project_id']}/{dataset_id}/", row["object_key"])
                self.assertIsNone(row["csv"])
                self.assertEqual(storage.read_content(row, "csv"), content)


class S3AdapterTest(unittest.TestCase):
    def test_conditional_put_and_persisted_readback(self):
        client = boto3.client("s3", region_name="us-east-1",
                              aws_access_key_id="S3RVER", aws_secret_access_key="S3RVER")
        store = storage.S3Store(client, "qbt-test")
        content = b"data"
        ref = storage.Reference("key", hashlib.sha256(content).hexdigest(), len(content))
        with Stubber(client) as provider:
            provider.add_response("put_object", {}, {
                "Bucket": "qbt-test", "Key": "key", "Body": content, "IfNoneMatch": "*",
                "ContentType": "text/plain", "CacheControl": "private, no-store",
                "ContentDisposition": 'attachment; filename="out.txt"',
            })
            provider.add_response("get_object", {
                "Body": StreamingBody(BytesIO(content), len(content)), "ContentLength": len(content),
            }, {"Bucket": "qbt-test", "Key": "key"})
            provider.add_response("get_object", {
                "Body": StreamingBody(BytesIO(b"oops"), len(content)), "ContentLength": len(content),
            }, {"Bucket": "qbt-test", "Key": "key"})
            store.put("key", content, "text/plain", "out.txt")
            self.assertEqual(store.read(ref), content)
            with self.assertRaisesRegex(storage.StorageError, "checksum"):
                store.read(ref)
            provider.assert_no_pending_responses()

    @pytest.mark.s3
    @unittest.skipUnless(os.getenv("QBT_TEST_OBJECT_ENDPOINT"), "requires an S3 test endpoint")
    def test_private_provider_preserves_immutable_objects_and_expires_links(self):
        endpoint = os.environ["QBT_TEST_OBJECT_ENDPOINT"]
        bucket = os.environ["QBT_TEST_OBJECT_BUCKET"]
        store = storage._s3_store(bucket, endpoint)
        key = f"expiry-test/{uuid4()}"
        content = b"private bytes"
        store.put(key, content, "text/plain", "test.txt")
        self.addCleanup(store.delete, key)
        with self.assertRaises(storage.StorageError) as conflict:
            store.put(key, b"replacement", "text/plain", "test.txt")
        self.assertEqual(conflict.exception.__cause__.response["ResponseMetadata"]["HTTPStatusCode"], 412)
        url = store.signed_url(key)
        with urlopen(url, timeout=5) as response:
            self.assertEqual(response.read(), content)
        with self.assertRaises(HTTPError) as unsigned:
            urlopen(url.split("?")[0], timeout=5)
        with unsigned.exception as response:
            self.assertEqual(response.code, 403)
        with patch("botocore.auth.get_current_datetime",
                   return_value=get_current_datetime() - timedelta(seconds=storage.LINK_SECONDS + 5)):
            expired_url = store.signed_url(key)
        with self.assertRaises(HTTPError) as expired:
            urlopen(expired_url, timeout=5)
        with expired.exception as response:
            self.assertEqual(response.code, 403)
            self.assertIn(b"expired", response.read())


if __name__ == "__main__":
    unittest.main()
