import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, select

from app.database import metadata, provider_leads, leadgost
from app.workers import leadgost as worker


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        metadata.create_all(self.engine)
        self.enterContext(patch.object(worker, "engine", self.engine))
        self.post = self.enterContext(patch.object(worker.requests, "post"))
        self.now = datetime.now(timezone.utc)
        with self.engine.begin() as db:
            for i, domain in enumerate(("old.test", "new.test", "unknown.test"), 1):
                db.execute(provider_leads.insert().values(
                    id=i, site=domain, lead_uid=str(i), headers={}, request_format="json",
                    received_at=self.now - timedelta(hours=3 if i == 1 else 0),
                    payload={"page": "https://" + domain + "/?utm_source=test", "phones": ["+12025550101"]},
                ))
        worker.enqueue(self.now - timedelta(hours=1), [(2, "dubai", False, "new.test"),
                                                       (1, "moscow", False, "old.test")])

    def test_excel_routes(self):
        from types import SimpleNamespace
        routes = worker.read_routes()
        for site, expected in [
            ("homeliga.ae", "dubai"), ("estate-dubai.ae", "dubai"),
            ("a-riviera.estate-dubai.ae", "homeliga"), ("altus.estate-dubai.ae", "dubai"),
            ("damacbay-2.ru", "dubai"), ("island-dubai.ru", "homeliga"),
            ("phuket.realestate-tai.ru", "thailand"), ("unknown.test", None),
        ]:
            row = SimpleNamespace(site=site, received_at=self.now, payload={"page": f"https://{site}/"})
            self.assertEqual(worker.channel_for(row, routes), expected, site)
        row.payload["page"] += "?utm_term=4otdelmsk"
        self.assertEqual(worker.channel_for(row, routes), "moscow")
        self.assertIsNone(worker.channel_for(row, [(5, "dubai", False, "4otdelmsk"),
                                                  (5, "moscow", False, "4otdelmsk")]))

    def test_email_first_and_retries(self):
        self.assertFalse(worker.deliver_one("key"))
        self.post.assert_not_called()
        with self.engine.begin() as db:
            db.execute(provider_leads.update().values(email_status="sent", email_sent_at=self.now))
            self.assertEqual(db.execute(select(leadgost.c.lead_id, leadgost.c.status)
                                        .order_by(leadgost.c.lead_id)).all(), [(2, "pending"), (3, "unassigned")])
        self.post.return_value.status_code = 503
        for delay in (1, 5, 15, 60, 180):
            self.assertTrue(worker.deliver_one("key"))
            self.assertFalse(worker.deliver_one("key"))
            with self.engine.begin() as db:
                job = db.execute(select(leadgost).where(leadgost.c.lead_id == 2)).one()
                self.assertEqual(job.next_at - job.updated_at, timedelta(minutes=delay))
                db.execute(leadgost.update().values(next_at=None))
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {"status": "duplicate"}
        self.assertTrue(worker.deliver_one("key"))
        self.assertFalse(worker.deliver_one("key"))
        self.assertEqual(self.post.call_count, 6)
        for call in self.post.call_args_list:
            self.assertTrue(call.args[0].endswith("/dubai"))
            self.assertEqual(call.kwargs["json"]["id"], "2")
            self.assertEqual(call.kwargs["json"]["utm_source"], "test")
        with self.engine.connect() as db:
            self.assertEqual(db.scalar(select(leadgost.c.status).where(leadgost.c.lead_id == 2)), "sent")
            self.assertEqual(db.scalar(select(provider_leads.c.email_status).where(provider_leads.c.id == 2)), "sent")

    def test_excluded_domain(self):
        import export_leads_to_sheet as sheets
        with self.engine.begin() as db:
            db.execute(provider_leads.update().where(provider_leads.c.id == 2).values(
                site="capreg.ru", email_status="excluded", email_last_error=worker.EXCLUSION_REASON))
        with patch.object(sheets, "engine", self.engine):
            rows = {r.lead_uid: r for r in sheets._fetch_recent_leads(self.now, 1)}
        self.assertIn("capreg.ru", rows["2"].row_values[12])
        self.assertEqual(rows["3"].row_values[13], worker.UNASSIGNED_REASON)
        self.assertTrue(worker.delivery_excluded("CAPREG.RU", None))
        self.assertTrue(worker.delivery_excluded("", "https://www.capreg.ru/path"))
        self.assertFalse(worker.delivery_excluded("notcapreg.ru", "https://other.ru/?ref=capreg.ru"))

    def test_disabled_and_invalid_routes(self):
        with patch.dict("os.environ", LEADGOST_ENABLED="false"):
            worker.main()
        self.post.assert_not_called()
        with patch.object(worker, "ROUTES") as file:
            file.read_text.return_value = "dubai: [a.test]\nmoscow: [a.test]\nthailand:\nhomeliga:\nunassigned:"
            with self.assertRaises(ValueError):
                worker.read_routes()
