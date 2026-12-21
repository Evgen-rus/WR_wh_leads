import smtplib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import create_engine, select

import export_leads_to_sheet
from app import database
from app.services import mailer
from app.workers import email_worker


SENDERS = (('one@example.com', 'one'), ('two@example.com', 'two'), ('three@example.com', 'three'))


class YandexRotationTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(database, 'engine', engine))
        self.enterContext(patch.object(email_worker, 'logger'))
        self.smtp = self.enterContext(patch.object(mailer.smtplib, 'SMTP_SSL')).return_value
        self.enterContext(patch.object(mailer, 'TO_EMAIL', 'recipient@example.com'))
        database.metadata.create_all(engine)

    def add_leads(self, count):
        with database.engine.begin() as connection:
            connection.execute(database.provider_leads.insert(), [
                {'id': n, 'lead_uid': str(n), 'request_format': 'json', 'payload': {}, 'headers': {},
                 'email_status': 'processing'}
                for n in range(1, count + 1)
            ])

    def state(self):
        with database.engine.connect() as connection:
            rotation = database.yandex_email_rotation.c
            return connection.execute(select(rotation.sender_index, rotation.sent_count)).one()

    def statuses(self):
        with database.engine.connect() as connection:
            return connection.execute(select(database.provider_leads.c.email_status)
                                      .order_by(database.provider_leads.c.id)).scalars().all()

    def test_871st_email_wraps_back_to_first_sender(self):
        self.add_leads(871)
        with patch.object(mailer.ssl, 'create_default_context'):
            for n in range(1, 872):
                email_worker._process_single_lead({'id': n}, SENDERS)

        self.assertEqual([call.args for call in self.smtp.login.call_args_list],
                         [SENDERS[0]] * 290 + [SENDERS[1]] * 290 + [SENDERS[2]] * 290 + [SENDERS[0]])
        self.assertEqual(self.state(), (0, 1))
        self.assertEqual(self.statuses(), ['sent'] * 871)

    def test_explicit_sender_refusal_falls_back_but_lost_reply_is_not_retried(self):
        self.add_leads(2)
        self.smtp.send_message.side_effect = [smtplib.SMTPDataError(452, b'sender quota'), None,
                                               smtplib.SMTPServerDisconnected('lost reply')]
        email_worker._process_single_lead({'id': 1}, SENDERS)
        email_worker._process_single_lead({'id': 2}, SENDERS)

        self.assertEqual([call.args for call in self.smtp.login.call_args_list],
                         [SENDERS[0], SENDERS[1], SENDERS[1]])
        self.assertEqual(self.state(), (1, 1))
        self.assertEqual(database.requeue_processing_email_leads(), 0)
        self.assertEqual(self.statuses(), ['sent', 'uncertain'])

    def test_all_senders_rejected_and_recipient_refused_use_normal_retries(self):
        self.add_leads(2)
        recipient_error = smtplib.SMTPRecipientsRefused({'recipient@example.com': (550, b'address rejected')})
        self.smtp.send_message.side_effect = [smtplib.SMTPDataError(452, b'sender quota')] * 3 + [recipient_error]
        email_worker._process_single_lead({'id': 1}, SENDERS)
        email_worker._process_single_lead({'id': 2}, SENDERS)

        self.assertEqual([call.args for call in self.smtp.login.call_args_list], [*SENDERS, SENDERS[0]])
        self.assertEqual(self.statuses(), ['pending', 'pending'])

    def test_recipient_450_pauses_the_queue_without_using_attempts_and_then_recovers(self):
        self.add_leads(2)
        refusal = smtplib.SMTPRecipientsRefused({'recipient@example.com': (450, b'recipient rate limit')})
        data_refusal = smtplib.SMTPDataError(450, b'recipient rate limit')
        self.smtp.send_message.side_effect = [refusal, data_refusal, refusal, refusal, refusal, None]
        rotation = database.yandex_email_rotation
        leads = database.provider_leads
        lead = {'id': 1, 'email_attempts': 2}
        with database.engine.begin() as connection:
            connection.execute(leads.update().where(leads.c.id == 1).values(email_attempts=2))

        for i, minutes in enumerate((5, 10, 20, 40, 40), 1):
            email_worker._process_single_lead(lead, SENDERS)
            self.assertTrue(database.yandex_recipient_is_paused())
            self.assertEqual(self.state(), (0, 0))
            with database.engine.connect() as connection:
                retry_at = connection.execute(select(rotation.c.recipient_retry_at)).scalar_one()
                remaining = retry_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
                self.assertAlmostEqual(remaining.total_seconds(), minutes * 60, delta=5)
            email_worker._process_single_lead({'id': 2}, SENDERS)
            self.assertEqual(self.smtp.send_message.call_count, i)
            self.assertEqual(self.statuses(), ['pending', 'pending'])

            with database.engine.begin() as connection:
                connection.execute(rotation.update().values(recipient_retry_at=datetime.now(timezone.utc) - timedelta(seconds=5)))
                connection.execute(leads.update().values(email_status='processing'))
            self.assertFalse(database.yandex_recipient_is_paused())

        email_worker._process_single_lead(lead, SENDERS)
        self.assertEqual([call.args for call in self.smtp.login.call_args_list], [SENDERS[0]] * 6)
        with database.engine.connect() as connection:
            snapshot = connection.execute(select(rotation)).one()
            self.assertIsNone(snapshot.recipient_retry_at)
            self.assertEqual(snapshot.recipient_backoff_step, 0)
            attempts = connection.execute(select(leads.c.email_attempts).order_by(leads.c.id)).scalars().all()
        self.assertEqual(attempts, [2, 0])
        self.assertEqual(self.state(), (0, 1))
        self.assertEqual(self.statuses(), ['sent', 'processing'])

    def test_evening_retry_requires_clear_queue_and_only_claims_confirmed_recipient_450_once(self):
        self.add_leads(7)
        leads = database.provider_leads
        rotation = database.yandex_email_rotation
        recipient_450 = "{'recipient@example.com': (450, b'Recipient has exceeded message rate limit')}"
        evening = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)  # 18:00 in Novosibirsk

        with database.engine.begin() as connection:
            connection.execute(leads.update().where(leads.c.id.in_([1, 2, 3, 4, 7])).values(
                email_status='failed', email_attempts=7, email_last_error=recipient_450))
            connection.execute(leads.update().where(leads.c.id == 1).values(email_last_error="(450, b'sender limit')"))
            connection.execute(leads.update().where(leads.c.id == 3).values(email_status='uncertain'))
            connection.execute(leads.update().where(leads.c.id == 4).values(
                email_last_error="(550, b'recipient rate limit reference 450')"))
            connection.execute(leads.update().where(leads.c.id == 5).values(email_status='pending'))
            connection.execute(rotation.insert().values(id=1, sender_index=2, sent_count=123,
                recipient_retry_at=datetime.now(timezone.utc) + timedelta(minutes=5)))

        self.assertIsNone(database.claim_evening_yandex_retry(7, evening))  # cooldown and queue
        with database.engine.begin() as connection:
            connection.execute(rotation.update().values(recipient_retry_at=None))
        self.assertIsNone(database.claim_evening_yandex_retry(7, evening))  # pending and processing
        with database.engine.begin() as connection:
            connection.execute(leads.update().where(leads.c.id == 6).values(email_status='sent'))
        self.assertIsNone(database.claim_evening_yandex_retry(7, evening))  # pending only
        with database.engine.begin() as connection:
            connection.execute(leads.update().where(leads.c.id == 5).values(email_status='sent'))
            connection.execute(rotation.update().values(recipient_retry_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
        self.assertIsNone(database.claim_evening_yandex_retry(7, evening))  # cooldown only
        with database.engine.begin() as connection:
            connection.execute(rotation.update().values(recipient_retry_at=datetime.now(timezone.utc) - timedelta(seconds=5)))

        self.assertIsNone(database.claim_evening_yandex_retry(7, evening - timedelta(seconds=1)))
        self.assertIsNone(database.claim_evening_yandex_retry(7, evening + timedelta(hours=6)))
        first = database.claim_evening_yandex_retry(7, evening)
        self.assertEqual((first['id'], first['email_attempts']), (2, 6))
        self.assertIsNone(database.claim_evening_yandex_retry(7, evening))  # one at a time
        with database.engine.begin() as connection:
            connection.execute(leads.update().where(leads.c.id == 2).values(email_status='failed', email_attempts=7))
        self.assertEqual(database.claim_evening_yandex_retry(7, evening)['id'], 7)
        self.assertEqual(self.state(), (2, 123))
        self.assertEqual(self.statuses(), ['failed', 'failed', 'uncertain', 'failed', 'sent', 'sent', 'processing'])

    def test_unisender_ignores_yandex_settings(self):
        self.add_leads(1)
        with patch.multiple(mailer, MAIL_PROVIDER='unisender', UNIS_SMTP_USERNAME='unis-user',
                            UNIS_SMTP_PASSWORD='unis-pass', UNIS_FROM_EMAIL='uni@example.com',
                            UNIS_TO_EMAIL='recipient@example.com', YANDEX_BACKUP_1_EMAIL=SENDERS[1][0]), \
                patch.object(mailer.smtplib, 'SMTP') as unisender:
            email_worker._process_single_lead({'id': 1}, mailer.get_yandex_rotation_senders())

        unisender.return_value.__enter__.return_value.login.assert_called_once_with('unis-user', 'unis-pass')
        self.smtp.send_message.assert_not_called()
        self.assertEqual(self.statuses(), ['sent'])
        with database.engine.connect() as connection:
            self.assertIsNone(connection.execute(select(database.yandex_email_rotation)).first())

    def test_sheet_displays_actual_sender_for_new_email_and_keeps_old_sent(self):
        self.add_leads(3)
        with database.engine.begin() as connection:
            connection.execute(database.provider_leads.update().where(database.provider_leads.c.id == 1)
                               .values(email_status='sent'))
        self.smtp.send_message.side_effect = [smtplib.SMTPDataError(452, b'sender quota'), None]
        email_worker._process_single_lead({'id': 2}, SENDERS)

        with patch.object(export_leads_to_sheet, 'engine', database.engine):
            rows = export_leads_to_sheet._fetch_recent_leads(datetime.now(timezone.utc), 1)

        self.assertEqual([row.email_status_text for row in rows],
                         ['sent', f'sent · {SENDERS[1][0]}', 'processing'])
        for row in rows:
            self.assertEqual(len(row.row_values), 14)
            self.assertEqual(row.row_values[13], '')
            self.assertEqual(row.row_values[12], row.email_status_text)

    def test_sheet_recovers_late_sends_after_outage_without_appending_old_leads(self):
        exporter = export_leads_to_sheet
        now = datetime(2026, 12, 5, 15, tzinfo=timezone.utc)
        old = datetime(2026, 9, 30, 20, 50, tzinfo=timezone.utc)
        confirmed = now - timedelta(hours=11)
        self.add_leads(7)
        leads = database.provider_leads
        with database.engine.begin() as connection:
            connection.execute(leads.update().where(leads.c.id <= 5).values(
                received_at=old, email_status='sent', email_sent_at=confirmed, email_sender=SENDERS[1][0],
            ))
            connection.execute(leads.update().where(leads.c.id == 4).values(email_status='uncertain'))
            connection.execute(leads.update().where(leads.c.id == 5).values(email_sent_at=old + timedelta(days=1)))
            connection.execute(leads.update().where(leads.c.id == 6).values(received_at=now))
            connection.execute(leads.update().where(leads.c.id == 7).values(
                received_at=now - timedelta(days=1), email_status='sent',
                email_sent_at=now - timedelta(hours=1), email_sender=SENDERS[2][0],
            ))

        checkpoint_dir = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        checkpoint = checkpoint_dir / 'sheets_export_test.checkpoint'
        last_export_at = (now - timedelta(hours=12)).isoformat()
        checkpoint.write_text(last_export_at, encoding='ascii')

        self.enterContext(patch.dict('os.environ', {'GOOGLE_SHEET_ID': 'test', 'EXPORT_LEADS_LOOKBACK_HOURS': '10'}))
        self.enterContext(patch.object(exporter, 'engine', database.engine))
        self.enterContext(patch.object(exporter, 'CHECKPOINT_DIRECTORY', checkpoint_dir))
        self.enterContext(patch.object(exporter, '_configure_logger'))
        self.enterContext(patch.object(exporter, '_build_sheets_service'))
        widths = {'Декабрь 2026': 14, 'Октябрь 2026': 13}
        self.enterContext(patch.object(exporter, '_ensure_sheet', return_value=(1, 1000, widths)))
        with database.engine.begin() as connection:
            connection.execute(database.leadgost.insert().values(
                lead_id=7, status='sent', channel='dubai', updated_at=now))

        sheet_values = {
            "'Декабрь 2026'!B2:B": [['Гость #2'], ['Гость #7']],
            "'Декабрь 2026'!M1:N": [exporter.HEADER[-2:], [f'sent · {SENDERS[1][0]}'], ['failed']],
            "'Октябрь 2026'!B2:B": [['Гость #1'], ['Гость #4'], ['Гость #5']],
            "'Октябрь 2026'!M1:M": [['Статус почта'], ['failed'], ['uncertain'], ['failed']],
        }
        writes = []

        def google_call(operation, _, **kwargs):
            if operation == 'spreadsheets.values.batchGet.uid_map':
                return {'valueRanges': [{'values': sheet_values[a1]} for a1 in kwargs['ranges']]}
            writes.append((operation, kwargs['body']))
            if len(writes) == 1:
                raise RuntimeError('Sheets unavailable')

        with patch.object(exporter, '_retry_google_call', side_effect=google_call):
            with self.assertRaisesRegex(RuntimeError, 'Sheets unavailable'):
                exporter.export_recent_leads_to_google_sheet(now_utc=now)
            self.assertEqual(checkpoint.read_text(encoding='ascii'), last_export_at)
            exporter.export_recent_leads_to_google_sheet(now_utc=now)

        expected_update = {
            'valueInputOption': 'RAW',
            'data': [
                {'range': "'Октябрь 2026'!M2", 'values': [[f'sent · {SENDERS[1][0]}']]},
                {'range': "'Декабрь 2026'!M3", 'values': [[f'sent · {SENDERS[2][0]}']]},
                {'range': "'Декабрь 2026'!N3", 'values': [['sent · dubai']]},
            ],
        }
        self.assertEqual(writes[:2], [('spreadsheets.values.batchUpdate.statuses', expected_update)] * 2)
        self.assertEqual(len(writes), 3)
        append_operation, append_body = writes[2]
        self.assertEqual(append_operation, 'spreadsheets.values.append.new_rows')
        self.assertEqual([row[1] for row in append_body['values']], ['Гость #6'])
        self.assertEqual(checkpoint.read_text(encoding='ascii'), now.isoformat())
        self.smtp.send_message.assert_not_called()
